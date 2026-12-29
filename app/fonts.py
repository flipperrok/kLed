"""Unified 5-font catalog and crisp 1-bit pixel rasterizer shared by app and BLE bridge.

Every text surface in kLed («Текст», «События», «Напоминания», «Пресеты») uses the same
5 bundled fonts, native bitmap strike snapping, and 1-bit threshold rasterization with
zero grey anti-aliasing so glyphs look pixel-for-pixel identical everywhere.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"

FONT_OPTIONS: list[dict[str, str]] = [
    {"id": "pixel", "name": "Пиксельный"},
    {"id": "pixel_thin", "name": "Пиксельный тонкий"},
    {"id": "arcade", "name": "Аркадный"},
    {"id": "bold", "name": "Жирный"},
    {"id": "regular", "name": "Обычный"},
]
FONT_IDS: tuple[str, ...] = tuple(f["id"] for f in FONT_OPTIONS)
DEFAULT_FONT = "pixel"

FONT_CANDIDATES: dict[str, list[str]] = {
    "pixel": [str(FONTS_DIR / "TerminusPixel16-Bold.ttf")],
    "pixel_thin": [str(FONTS_DIR / "TerminusPixel16-Medium.ttf")],
    "arcade": [str(FONTS_DIR / "PressStart2P-Regular.ttf")],
    "bold": [
        str(FONTS_DIR / "DejaVuSans-Bold.ttf"),
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ],
    "regular": [
        str(FONTS_DIR / "DejaVuSans.ttf"),
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ],
}

_tt_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
_char_cache: dict[tuple[str, int, str], tuple[list[list[int]], int]] = {}
_strip_cache: dict[tuple[str, int, int, int, str], Image.Image] = {}


def normalize_font(name: Optional[str]) -> str:
    key = (name or DEFAULT_FONT).strip().lower()
    if key == "narrow" or key not in FONT_IDS:
        return DEFAULT_FONT
    return key


def resolve_font(name: Optional[str]) -> Optional[str]:
    """Accept a logical font id (pixel/pixel_thin/arcade/bold/regular), file path, or None."""
    if name and os.path.isfile(name):
        return name
    key = normalize_font(name)
    for cand in FONT_CANDIDATES.get(key, FONT_CANDIDATES[DEFAULT_FONT]):
        if os.path.isfile(cand):
            return cand
    return None


def available_fonts() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in FONT_OPTIONS:
        key = item["id"]
        path = resolve_font(key)
        if path:
            out.append({"id": key, "name": item["name"], "label": item["name"], "path": path})
    return out


def resolve_strike(font_path: Optional[str], size: int, panel_h: int = 16) -> tuple[Optional[str], int, bool]:
    """Return (ttf_path, native_render_size, is_pixel_bitmap).

    - Pixel fonts snap to exact integer bitmap strikes (TerminusPixel 12/14/16, PressStart2P 8/16)
      so stems and diacritics never fracture or blur.
    - Vector fonts (DejaVu Bold / Regular) map their em size on 16 px panels so full Cyrillic
      strings including uppercase Й/Ё and descenders (р, у, щ, д) never clip top or bottom.
    """
    if font_path and os.path.isfile(font_path):
        return font_path, size, False
    key = normalize_font(font_path)
    if key == "pixel":
        if size <= 9:
            p = FONTS_DIR / "PressStart2P-Regular.ttf"
            return (str(p), 8, True) if p.is_file() else (resolve_font(key), size, False)
        strike = 12 if size <= 12 else (14 if size <= 14 else 16)
        p = FONTS_DIR / f"TerminusPixel{strike}-Bold.ttf"
        if p.is_file():
            return str(p), strike, True
    elif key == "pixel_thin":
        strike = 12 if size <= 12 else (14 if size <= 14 else 16)
        p = FONTS_DIR / f"TerminusPixel{strike}-Medium.ttf"
        if p.is_file():
            return str(p), strike, True
    elif key == "arcade":
        p = FONTS_DIR / "PressStart2P-Regular.ttf"
        if p.is_file():
            return str(p), (8 if size <= 11 else 16), True

    # Vector fonts (bold / regular): cap ppem on 16 px panels so true 1-bit ink height <= 15 px.
    eff = size
    if panel_h <= 16:
        if size >= 15:
            eff = 13
        elif size >= 12:
            eff = 12
        else:
            eff = max(6, size)
    return resolve_font(key), eff, False


def truetype_cached(font_file: str, eff_size: int) -> ImageFont.FreeTypeFont:
    k = (font_file, eff_size)
    hit = _tt_cache.get(k)
    if hit is None:
        hit = ImageFont.truetype(font_file, eff_size)
        _tt_cache[k] = hit
    return hit


def _char_1bit(font_file: str, eff_size: int, ch: str, threshold: int = 128) -> tuple[list[list[int]], int]:
    """Return (cropped_rows, top_rel_to_origin) for a single character at 1-bit threshold.

    ``top_rel_to_origin`` is the y coordinate of ``cropped_rows[0]`` when ``ch`` is drawn at y=0.
    Empty characters return ``([], 0)``.
    """
    ck = (font_file, eff_size, ch)
    hit = _char_cache.get(ck)
    if hit is not None:
        return hit
    font = truetype_cached(font_file, eff_size)
    l, t, r, b = font.getbbox(ch)
    if b <= t or r <= l:
        _char_cache[ck] = ([], 0)
        return ([], 0)
    pad = 4
    cw = max(1, (r - l) + pad * 2)
    ch_h = max(1, (b - t) + pad * 2)
    ox = pad - l
    oy = pad - t
    img = Image.new("L", (cw, ch_h), 0)
    ImageDraw.Draw(img).text((ox, oy), ch, fill=255, font=font)
    px = img.load()
    lit_ys = [y for y in range(ch_h) if any(px[x, y] >= threshold for x in range(cw))]
    if not lit_ys:
        _char_cache[ck] = ([], 0)
        return ([], 0)
    lit_xs = [x for x in range(cw) if any(px[x, y] >= threshold for y in lit_ys)]
    y0, y1 = lit_ys[0], lit_ys[-1]
    x0, x1 = lit_xs[0], lit_xs[-1]
    rows = [[1 if px[x, y] >= threshold else 0 for x in range(x0, x1 + 1)] for y in range(y0, y1 + 1)]
    out = (rows, y0 - oy)
    _char_cache[ck] = out
    return out


def rasterize_glyph_rows(
    text: str,
    size: int = 16,
    font_path: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
) -> list[list[list[int]]]:
    """Rasterize ``text`` into per-character ``panel_h``-tall 1-bit row matrices (0/1).

    Used identically by ``bridge.text_glyphs`` (wrapped in ``pixeljoy.protocol.Glyph``) and
    server-side image/GIF renderers (Events, Reminders, Status Presets).
    """
    req_size = max(6, min(int(size or panel_h), 32))
    font_file, eff_size, is_pixel = resolve_strike(font_path, req_size, panel_h=panel_h)
    text = text or " "
    if not font_file:
        space_w = max(3, panel_h // 3)
        return [[[0] * space_w for _ in range(panel_h)] for _ in text]

    font = truetype_cached(font_file, eff_size)
    space_w = max(
        3 if is_pixel and eff_size >= 14 else 2,
        int(round(font.getlength(" "))) - (1 if is_pixel else 0),
    )
    pad_after = 1 if (is_pixel and os.path.basename(font_file).startswith("PressStart2P") and eff_size >= 16) else 0

    parsed: list[Optional[tuple[list[list[int]], int]]] = []
    tops: list[int] = []
    bots: list[int] = []
    for ch in text:
        if ch == " ":
            parsed.append(None)
            continue
        crows, ctop = _char_1bit(font_file, eff_size, ch)
        if not crows:
            parsed.append(None)
            continue
        parsed.append((crows, ctop))
        tops.append(ctop)
        bots.append(ctop + len(crows))

    if not tops:
        return [[[0] * space_w for _ in range(panel_h)] for _ in text]

    min_top = min(tops)
    max_bot = max(bots)
    ink_h = max(1, max_bot - min_top)
    origin_y = (panel_h - ink_h) // 2 - min_top

    out: list[list[list[int]]] = []
    last_idx = len(parsed) - 1
    for idx, item in enumerate(parsed):
        if item is None:
            out.append([[0] * space_w for _ in range(panel_h)])
            continue
        crows, ctop = item
        gw = len(crows[0])
        trail = pad_after if idx < last_idx else 0
        full_w = gw + trail
        y_start = origin_y + ctop
        mat = [[0] * full_w for _ in range(panel_h)]
        for ry, crow in enumerate(crows):
            dy = y_start + ry
            if 0 <= dy < panel_h:
                mat[dy][:gw] = crow
        out.append(mat)
    return out


def render_strip_mask(
    text: str,
    size: int = 16,
    font_key: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
    gap: int = 1,
) -> Image.Image:
    """Compose ``text`` as a crisp 1-bit ``"L"`` mask (0 or 255) of height ``panel_h``.

    Width equals the exact horizontal ink span (with ``gap`` pixels between characters),
    matching ``bridge.glyphs_png`` pixel-for-pixel.
    """
    if not text:
        return Image.new("L", (0, panel_h), 0)
    ck = (str(font_key or DEFAULT_FONT), int(size), int(panel_h), int(gap), text)
    hit = _strip_cache.get(ck)
    if hit is not None:
        return hit
    glyphs = rasterize_glyph_rows(text, size=size, font_path=font_key, panel_h=panel_h)
    if not glyphs:
        return Image.new("L", (0, panel_h), 0)
    widths = [len(g[0]) for g in glyphs]
    total_w = sum(widths) + gap * max(0, len(glyphs) - 1)
    mask = Image.new("L", (max(1, total_w), panel_h), 0)
    px = mask.load()
    x0 = 0
    for g, gw in zip(glyphs, widths):
        for y, row in enumerate(g):
            for x, bit in enumerate(row):
                if bit:
                    px[x0 + x, y] = 255
        x0 += gw + gap
    if len(_strip_cache) > 1024:
        _strip_cache.clear()
    _strip_cache[ck] = mask
    return mask


def candidate_sizes_for_fit(font_key: Optional[str], max_size: int = 16) -> list[int]:
    """Ordered candidate logical sizes (largest first) without duplicate native strikes."""
    key = normalize_font(font_key)
    if key == "pixel":
        base = [16, 14, 12, 8]
    elif key == "pixel_thin":
        base = [16, 14, 12]
    elif key == "arcade":
        base = [16, 8]
    else:
        base = list(range(max_size, 7, -1))
    return [s for s in base if s <= max_size] or [base[-1]]


def fit_strip_mask(
    text: str,
    font_key: Optional[str] = DEFAULT_FONT,
    max_w: int = 64,
    panel_h: int = 16,
    max_size: int = 16,
) -> Image.Image:
    """Return the largest crisp 1-bit strip mask for ``text`` that fits ``max_w`` × ``panel_h``."""
    last: Optional[Image.Image] = None
    for sz in candidate_sizes_for_fit(font_key, max_size=max_size):
        m = render_strip_mask(text, size=sz, font_key=font_key, panel_h=panel_h)
        last = m
        if m.width <= max_w:
            return m
    return last if last is not None else Image.new("L", (0, panel_h), 0)


def paste_strip(
    img: Image.Image,
    mask: Image.Image,
    x: int,
    color: tuple[int, int, int],
    *,
    clip_x0: int = 0,
    clip_x1: Optional[int] = None,
) -> None:
    """Paste a 1-bit ``panel_h``-tall strip mask onto ``img`` at integer ``x`` with horizontal clipping."""
    if mask.width <= 0 or mask.height <= 0:
        return
    w, h = img.size
    x1_lim = w if clip_x1 is None else min(w, clip_x1)
    x0_lim = max(0, clip_x0)
    src_x0 = max(0, x0_lim - x)
    src_x1 = min(mask.width, x1_lim - x)
    if src_x1 <= src_x0:
        return
    mpx = mask.load()
    ipx = img.load()
    ymax = min(h, mask.height)
    for sy in range(ymax):
        for sx in range(src_x0, src_x1):
            if mpx[sx, sy]:
                ipx[x + sx, sy] = color

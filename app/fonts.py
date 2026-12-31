"""Unified pixel font engine shared by app and BLE bridge.

kLed has exactly two text faces:
  * the single main system face — TerminusPixel16-Bold (16 px default; compact
    14/12/10/8 px strikes of the same file only on non-scrolling surfaces that
    must fit statically);
  * the tiny 5x6 telemetry bitmap used only for the two telemetry lines in
    Astronomy and Ecology (astro._draw_tiny / eco.draw_5x6).

Horizontal scrolling is allowed only in Text, Events, Reminders and Home
Assistant notifications. Every other surface fits its text statically.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"

FONT_OPTIONS: list[dict[str, str]] = [
    {"id": "pixel", "name": "Пиксельный"},
]
FONT_IDS: tuple[str, ...] = tuple(f["id"] for f in FONT_OPTIONS)
DEFAULT_FONT = "pixel"
FIXED_FONT_SIZE = 16

FONT_CANDIDATES: dict[str, list[str]] = {
    "pixel": [str(FONTS_DIR / "TerminusPixel16-Bold.ttf")],
}

# Comfortable marquee reading speed in pixels per second (matches Events).
SCROLL_SPEED = 20.0

_tt_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
_char_cache: dict[tuple[str, int, str], tuple[list[list[int]], int]] = {}
_strip_cache: dict[tuple[str, int, int, int, str], Image.Image] = {}
_compact_strip_cache: dict[tuple[str, int, int, int, int, str], Image.Image] = {}


def normalize_font(name: Optional[str]) -> str:
    """Normalize any legacy or unknown font id to the single system face."""
    return DEFAULT_FONT


def resolve_font(name: Optional[str]) -> Optional[str]:
    """Return the only system font file, ignoring legacy ids / external paths."""
    for cand in FONT_CANDIDATES[DEFAULT_FONT]:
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
    """Return (ttf_path, render_size, is_pixel_bitmap).

    There is one system strike: TerminusPixel16-Bold at 16 px. Legacy ids,
    external paths and smaller/larger size requests are normalised to it.
    """
    return resolve_font(DEFAULT_FONT), FIXED_FONT_SIZE, True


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
    draw = ImageDraw.Draw(img)
    draw.fontmode = "1"  # crisp 1-bit rasterization (no grey AA)
    draw.text((ox, oy), ch, fill=255, font=font)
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
    size: int = FIXED_FONT_SIZE,
    font_path: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
) -> list[list[list[int]]]:
    """Rasterize ``text`` into per-character ``panel_h``-tall 1-bit row matrices (0/1).

    Always uses the canonical 16 px TerminusPixel16-Bold strike regardless of the
    requested ``size`` / ``font_path`` so every surface is pixel-identical.
    """
    font_file, eff_size, is_pixel = resolve_strike(font_path, size, panel_h=panel_h)
    text = text or " "
    if not font_file:
        space_w = max(3, panel_h // 3)
        return [[[0] * space_w for _ in range(panel_h)] for _ in text]
    return _rasterize_glyph_rows_at(font_file, eff_size, text, panel_h)


def _rasterize_glyph_rows_at(
    font_file: str,
    eff_size: int,
    text: str,
    panel_h: int = 16,
) -> list[list[list[int]]]:
    """Rasterize ``text`` in the canonical font file at an explicit compact strike."""
    font = truetype_cached(font_file, eff_size)
    space_w = max(3, int(round(font.getlength(" "))) - 1)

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
    for item in parsed:
        if item is None:
            out.append([[0] * space_w for _ in range(panel_h)])
            continue
        crows, ctop = item
        gw = len(crows[0])
        y_start = origin_y + ctop
        mat = [[0] * gw for _ in range(panel_h)]
        for ry, crow in enumerate(crows):
            dy = y_start + ry
            if 0 <= dy < panel_h:
                mat[dy][:gw] = crow
        out.append(mat)
    return out


def render_strip_mask(
    text: str,
    size: int = FIXED_FONT_SIZE,
    font_key: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
    gap: int = 1,
) -> Image.Image:
    """Compose ``text`` as a crisp 1-bit ``"L"`` mask (0 or 255) of height ``panel_h``.

    Width equals the exact horizontal ink span (with ``gap`` pixels between characters).
    Always renders in the single canonical 16 px face.
    """
    if not text:
        return Image.new("L", (0, panel_h), 0)
    size = FIXED_FONT_SIZE
    ck = (str(font_key or DEFAULT_FONT), int(size), int(panel_h), int(gap), text)
    hit = _strip_cache.get(ck)
    if hit is not None:
        return hit
    glyphs = rasterize_glyph_rows(text, size=size, font_path=font_key, panel_h=panel_h)
    mask = _compose_strip_mask(glyphs, panel_h, gap)
    if len(_strip_cache) > 1024:
        _strip_cache.clear()
    _strip_cache[ck] = mask
    return mask


def _compose_strip_mask(glyphs: list[list[list[int]]], panel_h: int, gap: int) -> Image.Image:
    """Lay rasterized ``panel_h``-tall glyph matrices left to right with a fixed pixel gap."""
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
    return mask


def render_compact_strip_mask(
    text: str,
    size: int,
    font_key: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
    gap: int = 1,
) -> Image.Image:
    """Compose a crisp 1-bit mask at a compact strike of the canonical font file.

    Deliberately separate from :func:`render_strip_mask` so the global fixed 16 px rule
    stays intact; only the Events live countdown (HH:MM:SS beside the icon) uses it, in
    the same canonical TerminusPixel16-Bold file at 14 px with normal 1 px tracking.
    """
    if not text:
        return Image.new("L", (0, panel_h), 0)
    font_file = resolve_font(font_key)
    if not font_file:
        return Image.new("L", (0, panel_h), 0)
    eff_size = int(size)
    gap = max(0, int(gap))
    ck = (font_file, eff_size, int(panel_h), gap, 0, text)
    hit = _compact_strip_cache.get(ck)
    if hit is not None:
        return hit
    glyphs = _rasterize_glyph_rows_at(font_file, eff_size, text, panel_h)
    mask = _compose_strip_mask(glyphs, panel_h, gap)
    if len(_compact_strip_cache) > 1024:
        _compact_strip_cache.clear()
    _compact_strip_cache[ck] = mask
    return mask


def rasterize_compact_glyph_rows(
    text: str,
    size: int,
    font_key: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
) -> list[list[list[int]]]:
    """Per-character bitmaps at a compact canonical strike, aligned on a common baseline."""
    font_file = resolve_font(font_key)
    if not font_file:
        return []
    return _rasterize_glyph_rows_at(font_file, int(size), text or " ", int(panel_h))


def fit_compact_strip_mask(
    text: str,
    max_w: int,
    *,
    sizes: tuple[int, ...] = (16, 14, 12, 10, 8),
    font_key: Optional[str] = DEFAULT_FONT,
    panel_h: int = 16,
    gap: int = 1,
) -> tuple[Image.Image, int]:
    """Return ``(mask, strike)`` with the largest canonical compact strike fitting ``max_w``."""
    best_mask = Image.new("L", (0, panel_h), 0)
    best_size = int(sizes[-1]) if sizes else FIXED_FONT_SIZE
    for sz in sizes:
        mask = render_compact_strip_mask(
            text, size=int(sz), font_key=font_key, panel_h=panel_h, gap=gap,
        )
        best_mask, best_size = mask, int(sz)
        if mask.width <= int(max_w):
            return best_mask, best_size
    return best_mask, best_size


def candidate_sizes_for_fit(font_key: Optional[str], max_size: int = FIXED_FONT_SIZE) -> list[int]:
    """The only candidate size is the fixed 16 px system strike (never shrink)."""
    return [FIXED_FONT_SIZE]


def fit_strip_mask(
    text: str,
    font_key: Optional[str] = DEFAULT_FONT,
    max_w: int = 64,
    panel_h: int = 16,
    max_size: int = FIXED_FONT_SIZE,
) -> Image.Image:
    """Return the fixed-size 16 px strip mask; callers scroll it when wider than ``max_w``."""
    return render_strip_mask(text, size=FIXED_FONT_SIZE, font_key=font_key, panel_h=panel_h)


def scroll_span(text_w: int, view_w: int) -> int:
    """Number of horizontal pixels to travel so the whole line is revealed."""
    return max(0, int(text_w) - int(view_w))


def pingpong_offset(span: int, elapsed_s: float, speed: float = SCROLL_SPEED) -> int:
    """Ping-pong scroll offset (0..span) over time at ``speed`` px/s."""
    if span <= 0:
        return 0
    spd = max(1e-6, float(speed))
    period = 2.0 * span / spd
    t = (max(0.0, float(elapsed_s)) % period) / period
    tri = 1.0 - abs(2.0 * t - 1.0)
    return int(round(span * tri))


def scroll_offsets(text_w: int, view_w: int, frame_ms: int = 100,
                   speed: float = SCROLL_SPEED) -> list[int]:
    """Discrete ping-pong scroll offsets covering the full line at ~``speed`` px/s.

    Used by frame-based surfaces (weather, presets, finance, alerts). Short lines
    return ``[0]`` (centered, static).
    """
    span = scroll_span(text_w, view_w)
    if span <= 0:
        return [0]
    step_ms = max(10, int(frame_ms))
    step = max(1, int(round(max(1.0, float(speed)) * step_ms / 1000.0)))
    n = max(1, int(round(span / float(step))))
    forward = [int(round(span * i / float(n))) for i in range(n + 1)]
    # Keep endpoints exactly and return smoothly without a blank frame.
    rev = forward[-2:0:-1]
    return forward + rev


def paste_strip(
    img: Image.Image,
    mask: Image.Image,
    x: int,
    color: tuple[int, int, int],
    *,
    clip_x0: int = 0,
    clip_x1: Optional[int] = None,
    y: int = 0,
) -> None:
    """Paste a 1-bit ``panel_h``-tall strip mask onto ``img`` at integer ``x``/``y`` with horizontal clipping."""
    if mask.width <= 0 or mask.height <= 0:
        return
    w, h = img.size
    y = int(y)
    if y >= h:
        return
    src_y0 = max(0, -y)
    if src_y0 >= mask.height:
        return
    x1_lim = w if clip_x1 is None else min(w, clip_x1)
    x0_lim = max(0, clip_x0)
    src_x0 = max(0, x0_lim - x)
    src_x1 = min(mask.width, x1_lim - x)
    if src_x1 <= src_x0:
        return
    mpx = mask.load()
    ipx = img.load()
    ymax = min(mask.height - src_y0, h - y)
    for sy in range(src_y0, src_y0 + ymax):
        dy = y + sy
        for sx in range(src_x0, src_x1):
            if mpx[sx, sy]:
                ipx[x + sx, dy] = color

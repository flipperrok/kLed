"""Server-rendered text effects and scrolling (64x16 GIF cycles).

Hardware notes (verified on P0AE_E721, AC6951C, firmware 1.8.9 / 1.9.6):
1. The firmware GIF player (SHOW_GIF 0x0C) honors per-frame GIF89a GCE delays: at
   ``speed=600`` (``tag_03=450``) ``effective_ms = int16_t(delay_cs * 10 + tag_03 - 450)``
   runs on the 24 MHz crystal phase accumulator (``next_frame_ms += effective_ms``) with
   a ``+100 ms`` mode-switch startup delay before frame 0. Because ``effective_ms`` is
   cast to ``int16_t`` (max ``32,767 ms``), ``delay_cs`` is capped at ``3000`` (``30.0 s``).
2. The AC6951C dynamic file slot accepts files up to 28 KiB (28,672 bytes).
3. ``encode_exact_gif`` writes pure full-frame 64x16 GIF89a (``mcs=8``, ``disposal=2``)
   with a single Global Color Table (4..32 entries), memoized LZW blocks for hold frames,
   and zero Local Color Tables, keeping cycles below 25.5 KB so web preview and the
   physical panel match 1:1.
"""
from __future__ import annotations

import colorsys
import io
import math
import random
import struct
from typing import Callable, Sequence

from PIL import Image

FX_IDS = [
    "static",
    "scroll_left",
    "scroll_right",
    "blink",
    "typewriter",
    "slide",
    "decode",
    "scanline",
    "pulse",
    "wave",
    "glitch",
    "hue",
    "reveal",
]

BLACK = (0, 0, 0)
HW_FRAME_MS = 20  # 50 fps fixed hardware GIF tick (20 ms = 2 centiseconds in GIF89a)
DEFAULT_SPEED = 25  # calm everyday default on 0..100 scale
DEFAULT_GIF_SPEED = 600
MAX_PANEL_GIF_BYTES = 28_000  # AC6951C dynamic slot is 28 KiB (28,672 B); 672 B safety margin
DECODE_HOLD_FRAMES = 2000 // HW_FRAME_MS  # exact 2.0 s hold on decoded text


def _is_space_glyph(g) -> bool:
    return not any(any(r) for r in g.rows)


def _strip(glyphs: Sequence, panel_h: int) -> tuple[list[list[int]], list[int], int]:
    widths = [len(g.rows[0]) if g.rows else 0 for g in glyphs]
    total = sum(widths) + max(0, len(glyphs) - 1)
    rows = [[0] * total for _ in range(panel_h)]
    x = 0
    starts = []
    for g, w in zip(glyphs, widths):
        starts.append(x)
        for y in range(min(panel_h, len(g.rows))):
            row = g.rows[y]
            for xx in range(min(w, len(row))):
                if row[xx]:
                    rows[y][x + xx] = 1
        x += w + 1
    return rows, starts, total


def _glyphs_width(glyphs: Sequence) -> int:
    if not glyphs:
        return 0
    return sum((len(g.rows[0]) if g.rows else 0) for g in glyphs) + max(0, len(glyphs) - 1)


def _paginate_glyphs(glyphs: Sequence, panel_w: int) -> list[tuple[list, int]]:
    """Split glyphs into pages that each fit ``<= panel_w`` px, breaking on spaces first.

    Returns a list of ``(page_glyphs, global_x_start)`` so static rainbow colouring stays
    consistent across pages and 100% of the user's text is shown.
    """
    if not glyphs:
        return [([], 0)]
    _, starts, total = _strip(glyphs, len(glyphs[0].rows) if glyphs[0].rows else 16)
    if total <= panel_w:
        return [(list(glyphs), 0)]

    # Group into words (non-space runs) separated by space runs
    words: list[list[int]] = []
    cur: list[int] = []
    for idx, g in enumerate(glyphs):
        if _is_space_glyph(g):
            if cur:
                words.append(cur)
                cur = []
        else:
            cur.append(idx)
    if cur:
        words.append(cur)
    if not words:
        return [(list(glyphs[:1]), 0)]

    # Split any single word wider than panel_w into character chunks <= panel_w
    chunks: list[list[int]] = []
    for w_idxs in words:
        w_glyphs = [glyphs[i] for i in w_idxs]
        if _glyphs_width(w_glyphs) <= panel_w:
            chunks.append(w_idxs)
        else:
            sub: list[int] = []
            for i in w_idxs:
                cand = [glyphs[j] for j in (sub + [i])]
                if sub and _glyphs_width(cand) > panel_w:
                    chunks.append(sub)
                    sub = [i]
                else:
                    sub.append(i)
            if sub:
                chunks.append(sub)

    # Pack consecutive word chunks onto pages using the original space glyph(s) between them
    pages: list[tuple[list, int]] = []
    page_start_idx = chunks[0][0]
    page_end_idx = chunks[0][-1]
    for nxt in chunks[1:]:
        cand_slice = list(glyphs[page_start_idx : nxt[-1] + 1])
        if _glyphs_width(cand_slice) <= panel_w:
            page_end_idx = nxt[-1]
        else:
            pages.append((list(glyphs[page_start_idx : page_end_idx + 1]), starts[page_start_idx]))
            page_start_idx = nxt[0]
            page_end_idx = nxt[-1]
    pages.append((list(glyphs[page_start_idx : page_end_idx + 1]), starts[page_start_idx]))
    return pages


def _hsl(h: float, s: float = 1.0, l: float = 0.55) -> tuple[int, int, int]:
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, l, s)
    return int(r * 255), int(g * 255), int(b * 255)


def rainbow_color_at(sx: int, total_w: int) -> tuple[int, int, int]:
    """Static rainbow gradient across the text strip — strictly independent of speed."""
    span = max(48, total_w)
    # Left edge is red (hue 0), right edge is violet. Scrolling left enters with the
    # left edge first, so the visible order is red → yellow → green → cyan → blue → violet.
    return _hsl((sx * 300.0 / span) % 360)


def _canvas(w: int, h: int, color=BLACK) -> tuple[Image.Image, list]:
    img = Image.new("RGB", (w, h), color)
    return img, [img.load(), w, h]


def _blit(
    px,
    rows,
    tw: int,
    xoff: int,
    yoff: int,
    w: int,
    h: int,
    color_at: Callable[[int, int, int], tuple | None] | None,
):
    for y in range(len(rows)):
        ty = y + yoff
        if ty < 0 or ty >= h:
            continue
        row = rows[y]
        for sx in range(tw):
            if not row[sx]:
                continue
            tx = sx + xoff
            if tx < 0 or tx >= w:
                continue
            c = color_at(tx, ty, sx) if color_at else (255, 255, 255)
            if c is not None:
                px[tx, ty] = c


def gif_lzw_encode(indices: bytes, mcs: int) -> bytes:
    """Compact GIF89a LZW encoder supporting 2..8-bit minimum code size."""
    mcs = max(2, min(8, int(mcs)))
    clear_code = 1 << mcs
    eoi_code = clear_code + 1
    next_code = eoi_code + 1
    code_size = mcs + 1
    max_code = 1 << code_size

    table: dict[bytes, int] = {bytes([i]): i for i in range(clear_code)}
    bit_buf = clear_code
    bit_len = code_size
    raw_out = bytearray()

    w = b""
    for px in indices:
        b = bytes([px])
        wb = w + b
        if wb in table:
            w = wb
        else:
            bit_buf |= table[w] << bit_len
            bit_len += code_size
            while bit_len >= 8:
                raw_out.append(bit_buf & 0xFF)
                bit_buf >>= 8
                bit_len -= 8
            if next_code < 4096:
                table[wb] = next_code
                if next_code == max_code and code_size < 12:
                    code_size += 1
                    max_code = 1 << code_size
                next_code += 1
            else:
                bit_buf |= clear_code << bit_len
                bit_len += code_size
                while bit_len >= 8:
                    raw_out.append(bit_buf & 0xFF)
                    bit_buf >>= 8
                    bit_len -= 8
                table = {bytes([i]): i for i in range(clear_code)}
                code_size = mcs + 1
                max_code = 1 << code_size
                next_code = eoi_code + 1
            w = b

    if w:
        bit_buf |= table[w] << bit_len
        bit_len += code_size
    bit_buf |= eoi_code << bit_len
    bit_len += code_size
    while bit_len > 0:
        raw_out.append(bit_buf & 0xFF)
        bit_buf >>= 8
        bit_len -= 8

    blocks = bytearray([mcs])
    for i in range(0, len(raw_out), 255):
        chunk = raw_out[i : i + 255]
        blocks.append(len(chunk))
        blocks += chunk
    blocks.append(0)
    return bytes(blocks)


def _dirty_rect(prev: bytes, cur: bytes, w: int, h: int) -> tuple[int, int, int, int, bytes]:
    if prev == cur:
        return 0, 0, 1, 1, bytes([cur[0]])
    y0, y1 = 0, h - 1
    while y0 < h and prev[y0 * w : (y0 + 1) * w] == cur[y0 * w : (y0 + 1) * w]:
        y0 += 1
    while y1 > y0 and prev[y1 * w : (y1 + 1) * w] == cur[y1 * w : (y1 + 1) * w]:
        y1 -= 1
    x0, x1 = w - 1, 0
    for y in range(y0, y1 + 1):
        rp = prev[y * w : (y + 1) * w]
        rc = cur[y * w : (y + 1) * w]
        if rp == rc:
            continue
        lx = 0
        while rp[lx] == rc[lx]:
            lx += 1
        rx = w - 1
        while rp[rx] == rc[rx]:
            rx -= 1
        if lx < x0:
            x0 = lx
        if rx > x1:
            x1 = rx
    dw, dh = x1 - x0 + 1, y1 - y0 + 1
    sub = bytearray(dw * dh)
    for dy in range(dh):
        off = (y0 + dy) * w + x0
        sub[dy * dw : (dy + 1) * dw] = cur[off : off + dw]
    return x0, y0, dw, dh, bytes(sub)


def _make_palette(frames: list[Image.Image], n_colors: int = 16) -> bytes:
    """Deterministic palette computed from canonical frames (never depends on playback speed)."""
    w, h = frames[0].size
    c = 4
    while c < n_colors and c < 32:
        c *= 2
    if len(frames) > 48:
        sample = frames[:: max(1, len(frames) // 48)]
    else:
        sample = frames
    montage = Image.new("RGB", (w * len(sample), h))
    for i, fr in enumerate(sample):
        montage.paste(fr, (i * w, 0))
    quant = montage.quantize(colors=c, method=Image.MEDIANCUT)
    pal = list(quant.getpalette()[: c * 3])
    while len(pal) < c * 3:
        pal += [0, 0, 0]
    return bytes(pal)


def _pal_ref(palette: bytes) -> Image.Image:
    ref = Image.new("P", (1, 1))
    ref.putpalette(list(palette))
    return ref


def quantize_rgb(img: Image.Image, palette: bytes) -> Image.Image:
    """Map an RGB image onto a fixed palette and return RGB (identical colours to GIF frames)."""
    return img.convert("RGB").quantize(palette=_pal_ref(palette), dither=Image.Dither.NONE).convert("RGB")


_PALETTE_CACHE: dict[tuple, bytes] = {}


def _rainbow_scroll_palette() -> bytes:
    """Fixed 8-colour spectrum (black + 7 evenly spaced hues 0..300°) for scrolling rainbow.

    Using explicit ordered hues instead of median-cut avoids missing red/orange and
    keeps the visible sequence red → yellow → green → cyan → blue → violet.
    7 hues + black = 8 palette entries, which lets 145-147 phases fit the panel slot.
    """
    pal: list[tuple[int, int, int]] = [BLACK]
    for i in range(7):
        pal.append(_hsl(300.0 * i / 6.0))
    return bytes(v for c in pal for v in c)


def _canonical_palette(
    effect: str,
    glyphs: Sequence,
    panel_w: int,
    panel_h: int,
    color: tuple[int, int, int],
    rainbow: bool,
) -> bytes:
    """Fixed colour palette for a text mode, computed once from canonical frames at default speed.

    Changing the speed slider only changes frame timing/count, never this palette.
    """
    key = (effect, rainbow, color, panel_w, panel_h)
    pal = _PALETTE_CACHE.get(key)
    if pal is not None:
        return pal
    if effect in ("scroll_left", "scroll_right") and rainbow:
        pal = _rainbow_scroll_palette()
        _PALETTE_CACHE[key] = pal
        return pal
    frames, _interval, _tw = build_frames(
        effect, glyphs, panel_w, panel_h, color, 25, rainbow=rainbow, once=False
    )
    if rainbow or effect in ("hue", "decode", "scanline", "pulse"):
        colors = 16
    else:
        colors = 4
    pal = _make_palette(frames if frames else [Image.new("RGB", (panel_w, panel_h), BLACK)], colors)
    _PALETTE_CACHE[key] = pal
    return pal


MAX_AC6951C_DELAY_CS = 3000  # 30,000 ms <= 32,767 ms int16_t cap in AC6951C GIF timer (0x1E293E4)


def _encode_gif_raw(frames: list[Image.Image], delay_cs: int, palette: bytes, use_delta: bool = False) -> bytes:
    w, h = frames[0].size
    c = max(4, min(32, len(palette) // 3))
    ct_bits = c.bit_length() - 2  # 4->1, 8->2, 16->3, 32->4
    # Physical panel's GIF decoder expects standard 8-bit LZW minimum code size (Pillow-style).
    mcs = 8
    pal = list(palette[: c * 3])
    pal_ref = _pal_ref(palette)
    delay_cs = max(2, min(MAX_AC6951C_DELAY_CS, int(delay_cs)))

    out = bytearray()
    out += b"GIF89a" + struct.pack("<HHBBB", w, h, 0x80 | 0x70 | ct_bits, 0, 0) + bytes(pal)
    out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    disp_byte = 0x04 if use_delta else 0x08  # disposal=1 for delta sub-frames, disposal=2 for full frames
    gce = bytes([0x21, 0xF9, 0x04, disp_byte]) + struct.pack("<H", delay_cs) + b"\x00\x00"

    lzw_cache: dict[bytes, bytes] = {}
    q_cache: dict[bytes, bytes] = {}
    prev_idx: bytes | None = None

    for fr in frames:
        rgb_bytes = fr.tobytes()
        idx_bytes = q_cache.get(rgb_bytes)
        if idx_bytes is None:
            idx_bytes = fr.quantize(palette=pal_ref, dither=Image.Dither.NONE).tobytes()
            q_cache[rgb_bytes] = idx_bytes

        if use_delta and prev_idx is not None:
            x0, y0, dw, dh, sub = _dirty_rect(prev_idx, idx_bytes, w, h)
        else:
            x0, y0, dw, dh, sub = 0, 0, w, h, idx_bytes
        prev_idx = idx_bytes

        lzw = lzw_cache.get(sub)
        if lzw is None:
            lzw = gif_lzw_encode(sub, mcs)
            lzw_cache[sub] = lzw
        out += gce + struct.pack("<BHHHHB", 0x2C, x0, y0, dw, dh, 0) + lzw

    out.append(0x3B)
    return bytes(out)


def encode_exact_gif(
    frames: list[Image.Image],
    delay_ms: int = HW_FRAME_MS,
    base_colors: int = 16,
    max_bytes: int = MAX_PANEL_GIF_BYTES,
    palette: bytes | None = None,
) -> bytes:
    """Encode RGB frames into a compact GIF89a with 1:1 frame count and <= max_bytes size."""
    delay_cs = max(2, int(round(delay_ms / 10.0)))
    if palette is not None:
        # Always emit full 64x16 frames (disposal=2): panel hardware cannot composite delta sub-frames.
        return _encode_gif_raw(frames, delay_cs, palette, use_delta=False)
    top_c = max(4, min(32, int(base_colors)))
    candidates = sorted({top_c, *(c for c in (16, 8, 4) if c <= top_c)}, reverse=True)
    raw = b""
    # Full 64x16 frames only for universal hardware compatibility
    for c_try in candidates:
        pal = _make_palette(frames, c_try)
        raw = _encode_gif_raw(frames, delay_cs, pal, use_delta=False)
        if len(raw) <= max_bytes:
            return raw
    return raw


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# Human-readable calibration (0..100):
# - animations/effects: cycle anchors from 7.0 s at 1 to 1.2 s at 100 (50 -> 2.2, 30 -> 3.1);
# - scrolling text: reading speed in px/s: 100 -> 50, 50 -> 26, 30 -> 16.4, 5 -> 4.4 px/s.
# The panel honors per-frame GIF delays (verified on hardware), so every speed uses one
# full-frame GIF with 60-76 spatial phases; slower speeds only increase the frame delay.
ANIM_ANCHORS: tuple[tuple[float, float], ...] = (
    (1.0, 7.0),
    (5.0, 5.6),
    (10.0, 4.8),
    (20.0, 3.7),
    (30.0, 3.1),
    (50.0, 2.2),
    (75.0, 1.55),
    (100.0, 1.2),
)
MAX_TEXT_PHASES = 76  # non-scroll effects (per-page logic) stay inside the 25.5 KB target
MAX_SCROLL_PHASES = 160  # scrolling text is sparse: up to 160 phases still fit the slot


def anim_cycle_s(speed: float) -> float:
    s = max(1.0, min(100.0, float(speed)))
    pts = ANIM_ANCHORS
    if s <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if s <= x1:
            return y0 + (y1 - y0) * (s - x0) / (x1 - x0)
    return pts[-1][1]


def scroll_pps(speed: float) -> float:
    """Reading speed of scrolling text in px/s on the 0..100 scale."""
    s = max(1.0, min(100.0, float(speed)))
    return 2.0 + 0.48 * s


def native_scroll_speed(speed: float) -> int:
    """Native hardware text speed: step = acc/25 px per 50 fps pass (25 = 50 px/s)."""
    s = max(1.0, min(100.0, float(speed)))
    return max(1, min(25, int(round(scroll_pps(s) / 2.0))))


def pick_gif_timing(cycle_ms: float, max_frames: int) -> tuple[int, int, int]:
    """Choose (frames, interval_ms, actual_cycle_ms) with centisecond GIF delays."""
    candidates = []
    for dc in range(2, 255):
        n = int(round(cycle_ms / (dc * 10.0)))
        if n > max_frames:
            continue
        if n < 24:
            break
        actual = n * dc * 10
        candidates.append((n, dc, actual, abs(actual - cycle_ms)))
        if n <= 24:
            break
    if not candidates:
        return 1, max(20, int(round(cycle_ms / 10.0)) * 10), max(20, int(round(cycle_ms / 10.0)) * 10)
    tol = max(35.0, cycle_ms * 0.02)
    good = [c for c in candidates if c[3] <= tol]
    if good:
        n, dc, actual, _err = max(good, key=lambda c: (c[0], -c[3]))
    else:
        n, dc, actual, _err = min(candidates, key=lambda c: (c[3], -c[0]))
    return n, dc * 10, actual


def _speed_timing(speed: int) -> tuple[int, int]:
    """Return (frames, interval_ms) for a non-scroll text animation at speed 0..100."""
    s = max(1, min(100, int(speed)))
    n, interval, _actual = pick_gif_timing(anim_cycle_s(s) * 1000.0, MAX_TEXT_PHASES)
    return n, interval


def _resample(frames: list[Image.Image], target_n: int) -> list[Image.Image]:
    if not frames or len(frames) == target_n:
        return list(frames)
    if target_n <= 1:
        return [frames[0]]
    src_n = len(frames)
    return [frames[int(round(i * (src_n - 1) / float(target_n - 1)))] for i in range(target_n)]


def _interp_positions(a: int, b: int, n: int) -> list[int]:
    if n <= 1:
        return [int(round(b if n == 1 else a))]
    return [int(round(a + (b - a) * i / float(n - 1))) for i in range(n)]


def build_frames(
    effect: str,
    glyphs: Sequence,
    panel_w: int,
    panel_h: int,
    color: tuple[int, int, int],
    speed: int = DEFAULT_SPEED,
    rainbow: bool = False,
    once: bool = False,
) -> tuple[list[Image.Image], int, int]:
    """Return (frames, frame_interval_ms, text_width_px).

    ``speed`` is 0..100: 0 -> one static PNG frame; 1 -> slowest (most frames);
    100 -> fastest (fewest frames). Every effect builds exactly its frame budget so
    speed changes are always visible and identical in web preview and on the panel.
    """
    rows, starts, full_tw = _strip(glyphs, panel_h)
    W, H = panel_w, panel_h
    s = max(0, min(100, int(speed)))

    def full_col(_tx: int, _ty: int, sx: int) -> tuple[int, int, int]:
        return rainbow_color_at(sx, full_tw) if rainbow else color

    # Speed 0 or explicit static render -> 1 static frame
    if s == 0 or effect == "static":
        x0 = 0 if full_tw >= W else (W - full_tw) // 2
        img, (px, _, _) = _canvas(W, H)
        _blit(px, rows, full_tw, x0, 0, W, H, full_col)
        return [img], 0, full_tw

    frames: list[Image.Image] = []

    # 1. Marquee scrolling: uniform reading speed (px/s), no blank pause frames
    if effect in ("scroll_left", "scroll_right"):
        if once and full_tw <= W:
            x_start = W if effect == "scroll_left" else -full_tw
            x_end = (W - full_tw) // 2
        else:
            x_start = W if effect == "scroll_left" else -full_tw
            x_end = -full_tw if effect == "scroll_left" else W
        dist = max(1, abs(x_end - x_start))
        cycle_ms = dist / scroll_pps(s) * 1000.0
        # Never generate duplicate frames: for short paths the phase count is the
        # pixel distance (+1 endpoint), so every frame is a real 1 px step. Paths
        # longer than the slot budget (up to MAX_SCROLL_PHASES phases) degrade
        # gracefully to uniform multi-pixel steps, with frame delay keeping px/s exact.
        max_phases = max(24, min(MAX_SCROLL_PHASES, dist + 1))
        total_n, interval_ms = pick_gif_timing(cycle_ms, max_phases)[:2]
        for i in range(total_n):
            frac = i / float(max(1, total_n - 1)) if total_n > 1 else 1.0
            x = int(round(x_start + (x_end - x_start) * frac))
            if i == total_n - 1:
                x = x_end
            img, (px, _, _) = _canvas(W, H)
            _blit(px, rows, full_tw, x, 0, W, H, full_col)
            frames.append(img)
        if once and full_tw > W:
            frames.append(Image.new("RGB", (W, H), BLACK))
        return frames, interval_ms, full_tw

    # 2. Typewriter: typing + blinking cursor hold, total frames = target count
    if effect == "typewriter":
        total_n, interval_ms = _speed_timing(s)
        widths = [len(g.rows[0]) if g.rows else 0 for g in glyphs]
        base_x0 = (W - full_tw) // 2 if full_tw <= W else 1
        typed_steps: list[Image.Image] = []
        for i in range(1, len(glyphs) + 1):
            end = starts[i - 1] + widths[i - 1]
            xoff = base_x0 if full_tw <= W else min(1, W - 4 - end)
            img, (px, _, _) = _canvas(W, H)
            sub = [r[:end] for r in rows]
            _blit(px, sub, end, xoff, 0, W, H, full_col)
            cx = xoff + end + 1
            if 0 <= cx < W - 1:
                ccol = rainbow_color_at(end, full_tw) if rainbow else color
                for yy in range(2, H - 2, 2):
                    px[cx, yy] = ccol
                    px[cx + 1, yy] = ccol
            typed_steps.append(img)
        typing_n = max(1, min(len(typed_steps), max(1, int(round(total_n * 0.72)))))
        hold_n = max(1, total_n - typing_n)
        frames.extend(_resample(typed_steps, typing_n))

        end_xoff = base_x0 if full_tw <= W else min(1, W - 4 - full_tw)
        hold_on, (px_on, _, _) = _canvas(W, H)
        _blit(px_on, rows, full_tw, end_xoff, 0, W, H, full_col)
        hold_cur = hold_on.copy()
        cx = end_xoff + full_tw + 1
        if 0 <= cx < W - 1:
            pcur = hold_cur.load()
            ccol = rainbow_color_at(full_tw, full_tw) if rainbow else color
            for yy in range(2, H - 2, 2):
                pcur[cx, yy] = ccol
                pcur[cx + 1, yy] = ccol
        for k in range(hold_n):
            frames.append(hold_cur if (k // max(1, hold_n // 2)) % 2 == 0 else hold_on)
        if once:
            frames.append(hold_on)
        return frames, interval_ms, full_tw

    # 3. Slide: enters, pans whole text if needed, holds, slides out — total = target count
    if effect == "slide":
        total_n, interval_ms = _speed_timing(s)
        x_in = (W - full_tw) // 2 if full_tw <= W else 0
        x_pan_end = x_in if full_tw <= W else (W - full_tw)
        n_enter = max(2, int(round(total_n * 0.22)))
        n_hold = max(1, int(round(total_n * 0.18)))
        n_exit = 0 if once else max(2, int(round(total_n * 0.22)))
        n_pan = max(1, total_n - n_enter - n_hold - n_exit)
        positions: list[int] = []
        positions += _interp_positions(W, x_in, n_enter)
        if full_tw > W:
            positions += _interp_positions(x_in, x_pan_end, n_pan)
        else:
            positions += [x_in] * n_pan
        positions += [x_pan_end] * n_hold
        if not once:
            positions += _interp_positions(x_pan_end, -full_tw - 2, n_exit)
        positions = _resample(positions, total_n)
        for pos in positions:
            img, (px, _, _) = _canvas(W, H)
            _blit(px, rows, full_tw, pos, 0, W, H, full_col)
            frames.append(img)
        return frames, interval_ms, full_tw

    # 4. Page-aware effects: total frame budget is shared across all pages
    pages = _paginate_glyphs(glyphs, W)[:6]
    n_pages = max(1, len(pages))
    t = (max(1, s) - 1) / 99.0

    if effect == "decode":
        # Single page: 2-second hold guaranteed by frame delay (not by a huge frame count)
        if n_pages == 1:
            cyc_ms = max(anim_cycle_s(s) * 1000.0, 2600.0)
            total_n, interval_ms = pick_gif_timing(cyc_ms, MAX_TEXT_PHASES)[:2]
            hold_n = max(1, min(total_n - 6, int(round(2000.0 / interval_ms))))
            scr_n = max(1, total_n - hold_n)
            page_counts = [total_n]
            scr_counts = [scr_n]
        else:
            total_n, interval_ms = _speed_timing(s)
            scr_n = max(3, min(10, int(round(10.0 * ((3.0 / 10.0) ** t)))))
            scr_counts = [scr_n] * n_pages
            remain = max(n_pages * 2, total_n - scr_n * n_pages)
            base = remain // n_pages
            extra = remain % n_pages
            page_counts = [scr_counts[i] + base + (1 if i < extra else 0) for i in range(n_pages)]
        per_page = list(zip(page_counts, scr_counts))
    else:
        total_n, interval_ms = _speed_timing(s)
        base = total_n // n_pages
        rem = total_n % n_pages
        per_page = [(base + (1 if i < rem else 0), 0) for i in range(n_pages)]

    for page_idx, (pg_glyphs, global_x) in enumerate(pages):
        per_page_n, scr_n = per_page[page_idx]
        pg_rows, pg_starts, pg_tw = _strip(pg_glyphs, H)
        x0 = max(0, (W - pg_tw) // 2)

        def base_col(_tx: int, _ty: int, sx: int, gx=global_x) -> tuple[int, int, int]:
            return rainbow_color_at(gx + sx, full_tw) if rainbow else color

        if effect == "blink":
            on_img, (px, _, _) = _canvas(W, H)
            _blit(px, pg_rows, pg_tw, x0, 0, W, H, base_col)
            off_img = Image.new("RGB", (W, H), BLACK)
            if per_page_n <= 1:
                frames.append(on_img)
            else:
                n_on = max(1, int(round(per_page_n * 0.65)))
                n_off = per_page_n - n_on
                if once and page_idx == len(pages) - 1:
                    frames += [off_img] * n_off + [on_img] * n_on
                else:
                    frames += [on_img] * n_on + [off_img] * n_off

        elif effect == "decode":
            pool = [g for g in glyphs if not _is_space_glyph(g)] or list(pg_glyphs)
            n_steps = 18
            rng = random.Random(len(pg_glyphs) * 37 + pg_tw + page_idx * 97)
            scramble: list[Image.Image] = []
            for f in range(n_steps):
                p = f / float(max(1, n_steps - 1))
                img, (px, _, _) = _canvas(W, H)
                xx = x0
                for g in pg_glyphs:
                    gw = len(g.rows[0]) if g.rows else 0
                    if _is_space_glyph(g):
                        xx += gw + 1
                        continue
                    locked = f == n_steps - 1 or rng.random() < (p ** 1.35)
                    use = g if locked else rng.choice(pool)
                    gr = use.rows
                    uw = len(gr[0]) if gr else 0
                    c = base_col(xx, 0, xx - x0) if locked else _hsl(rng.random() * 360, 0.85, 0.58)
                    for y in range(min(H, len(gr))):
                        for x in range(min(gw, uw)):
                            tx = xx + x
                            if 0 <= tx < W and gr[y][x]:
                                px[tx, y] = c
                    xx += gw + 1
                scramble.append(img)
            scr_frames = _resample(scramble, scr_n)
            clean_img, (cpx, _, _) = _canvas(W, H)
            _blit(cpx, pg_rows, pg_tw, x0, 0, W, H, base_col)
            hold_n = max(1, per_page_n - scr_n)
            frames.extend(scr_frames)
            frames.extend([clean_img] * hold_n)

        elif effect == "scanline":
            for f in range(per_page_n):
                img, (px, _, _) = _canvas(W, H)
                scan = int(round((f / float(max(1, per_page_n - 1))) * (W + 12))) - 6

                def col_at(tx: int, ty: int, sx: int, scan=scan, bfn=base_col):
                    bc = bfn(tx, ty, sx)
                    d = scan - tx
                    if 0 <= d < 3:
                        return (255, 255, 255)
                    if 3 <= d < 9:
                        k = (1.0 - (d - 3) / 6.0) * 0.55
                        return (int(255 * k + bc[0] * (1 - k)), int(255 * k + bc[1] * (1 - k)),
                                int(255 * k + bc[2] * (1 - k)))
                    return bc

                _blit(px, pg_rows, pg_tw, x0, 0, W, H, col_at)
                if 0 <= scan < W:
                    for yy in range(H):
                        px[scan, yy] = (255, 255, 255)
                frames.append(img)

        elif effect == "pulse":
            for f in range(per_page_n):
                phase = f / float(max(1, per_page_n))
                k = 0.20 + 0.80 * (0.5 - 0.5 * math.cos(2 * math.pi * phase))
                img, (px, _, _) = _canvas(W, H)
                _blit(px, pg_rows, pg_tw, x0, 0, W, H,
                      lambda tx, ty, sx, k=k, bfn=base_col: tuple(int(v * k) for v in bfn(tx, ty, sx)))
                frames.append(img)

        elif effect == "wave":
            for f in range(per_page_n):
                img, (px, _, _) = _canvas(W, H)
                amp = 0.0 if (once and f == per_page_n - 1) else 2.0
                for sx in range(pg_tw):
                    dy = int(round(amp * math.sin(2 * math.pi * (sx / 16.0 + f / float(max(1, per_page_n))))))
                    c = base_col(x0 + sx, 0, sx)
                    for y in range(H):
                        if pg_rows[y][sx]:
                            ty = y + dy
                            if 0 <= ty < H and 0 <= sx + x0 < W:
                                px[sx + x0, ty] = c
                frames.append(img)

        elif effect == "glitch":
            rng = random.Random(pg_tw * 7 + 13 + page_idx * 31)
            base_img = _canvas(W, H)[0]
            _blit(base_img.load(), pg_rows, pg_tw, x0, 0, W, H, base_col)
            base = []
            for f in range(20):
                if f in (3, 4, 11, 12):
                    img = base_img.copy()
                    px = img.load()
                    band_y = rng.randrange(0, max(1, H - 3))
                    band_h = rng.randint(2, 4)
                    shift = rng.choice((-2, -1, 1, 2))
                    band = base_img.crop((0, band_y, W, band_y + band_h)).transform(
                        (W, band_h), Image.AFFINE, (1, 0, -shift, 0, 1, 0), resample=Image.NEAREST
                    )
                    img.paste(band, (0, band_y))
                    for _ in range(4):
                        px[rng.randrange(W), rng.randrange(H)] = (255, 255, 255)
                    base.append(img)
                else:
                    base.append(base_img)
            frames.extend(_resample(base, per_page_n))

        elif effect == "hue":
            for f in range(per_page_n):
                img, (px, _, _) = _canvas(W, H)
                _blit(px, pg_rows, pg_tw, x0, 0, W, H,
                      lambda tx, _ty, _sx, f=f, n=per_page_n: _hsl(tx * 5 + f * 360.0 / max(1, n)))
                frames.append(img)

        elif effect == "reveal":
            n_wipe = max(1, int(round(per_page_n * 0.55)))
            n_hold = max(0, per_page_n - n_wipe)
            for f in range(n_wipe):
                img, (px, _, _) = _canvas(W, H)
                edge = int(round((f + 1) / float(n_wipe) * (pg_tw + 2)))
                _blit(px, pg_rows, pg_tw, x0, 0, W, H,
                      lambda tx, ty, sx, edge=edge, bfn=base_col: bfn(tx, ty, sx) if sx < edge else None)
                ex = x0 + edge
                if 0 <= ex < W:
                    for yy in range(H):
                        px[ex, yy] = (255, 255, 255)
                frames.append(img)
            full_img, (fpx, _, _) = _canvas(W, H)
            _blit(fpx, pg_rows, pg_tw, x0, 0, W, H, base_col)
            frames.extend([full_img] * n_hold)

        else:
            img, (px, _, _) = _canvas(W, H)
            _blit(px, pg_rows, pg_tw, x0, 0, W, H, base_col)
            frames.append(img)

    return frames, interval_ms, full_tw


def _fit_frames_to_slot(frames: list[Image.Image], palette: bytes, interval_ms: int = HW_FRAME_MS) -> tuple[list[Image.Image], bytes, int]:
    """Fit the GIF into the 28 KiB slot, preserving the cycle duration when frames are reduced."""
    old_n = len(frames)
    old_cs = max(2, int(round(interval_ms / 10.0)))

    def enc(fr: list[Image.Image], iv_ms: int) -> bytes:
        return encode_exact_gif(fr, iv_ms, max_bytes=MAX_PANEL_GIF_BYTES, palette=palette)

    raw = enc(frames, interval_ms)
    if len(raw) <= MAX_PANEL_GIF_BYTES or old_n <= 24:
        return frames, raw, interval_ms

    def adj_iv(new_n: int) -> int:
        return max(20, int(round(old_cs * old_n / float(new_n))) * 10)

    lo, hi = 24, old_n - 1
    best_n = 24
    best_iv = adj_iv(24)
    best_raw = enc(_resample(frames, 24), best_iv)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _resample(frames, mid)
        iv = adj_iv(mid)
        craw = enc(cand, iv)
        if len(craw) <= MAX_PANEL_GIF_BYTES:
            best_n, best_iv, best_raw = mid, iv, craw
            lo = mid + 1
        else:
            hi = mid - 1
    return _resample(frames, best_n), best_raw, best_iv


def fx_media(
    effect: str,
    glyphs: Sequence,
    panel_w: int,
    panel_h: int,
    color: tuple[int, int, int],
    speed: int = DEFAULT_SPEED,
    rainbow: bool = False,
    once: bool = False,
) -> tuple[bytes, str, int, int, bytes]:
    """Return (payload_bytes, kind 'png'|'gif', frame_interval_ms, n_frames, final_png_bytes)."""
    palette = _canonical_palette(effect, glyphs, panel_w, panel_h, color, rainbow)
    frames, interval, _ = build_frames(
        effect, glyphs, panel_w, panel_h, color, speed, rainbow=rainbow, once=once
    )
    final_png = _png(quantize_rgb(frames[-1], palette))
    if interval == 0 or len(frames) <= 1:
        return final_png, "png", 0, 1, final_png
    frames, gif_bytes, interval = _fit_frames_to_slot(frames, palette, interval)
    return gif_bytes, "gif", interval, len(frames), final_png


def fx_sprite(
    effect: str,
    glyphs: Sequence,
    panel_w: int,
    panel_h: int,
    color: tuple[int, int, int],
    speed: int = DEFAULT_SPEED,
    rainbow: bool = False,
    once: bool = False,
) -> tuple[bytes, int, int]:
    """All frames in one horizontal PNG sprite; returns (png, frame_count, interval_ms).

    Frames are quantized through the same canonical palette as the panel GIF so web preview
    colours and panel colours are identical at every speed.
    """
    palette = _canonical_palette(effect, glyphs, panel_w, panel_h, color, rainbow)
    frames, interval, _ = build_frames(
        effect, glyphs, panel_w, panel_h, color, speed, rainbow=rainbow, once=once
    )
    if interval > 0 and len(frames) > 1:
        frames, _raw, interval = _fit_frames_to_slot(frames, palette, interval)
    qframes = [quantize_rgb(fr, palette) for fr in frames]
    sprite = Image.new("RGB", (panel_w * len(qframes), panel_h), BLACK)
    for i, fr in enumerate(qframes):
        sprite.paste(fr, (i * panel_w, 0))
    return _png(sprite), len(qframes), interval

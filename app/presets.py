"""Built-in scenes generated on the server (64x16), in the project's own style.

Every animated scene is built as a seamless loop (last frame flows back into the
first), and "live" scenes (stars, fire, matrix, snow, meteor, fireflies) accept a
seed so the ticker can re-randomise them on every cycle.
"""
from __future__ import annotations

import colorsys
import io
import math
import random
import struct
from typing import Callable

from PIL import Image

SCENES = [
    {"id": "aurora", "name": "Сияние", "desc": "Волны полярного сияния", "cat": "Анимации"},
    {"id": "plasma", "name": "Плазма", "desc": "Мягкие цветные волны", "cat": "Анимации"},
    {"id": "spiral", "name": "Спираль", "desc": "Вращающийся неон", "cat": "Анимации"},
    {"id": "nebula", "name": "Туманность", "desc": "Космические облака и звёзды · бесшовный цикл", "cat": "Анимации"},
    {"id": "lava", "name": "Лава-лампа", "desc": "Плавные светящиеся пузыри · бесшовный цикл", "cat": "Анимации"},
    {"id": "stripes", "name": "Полосы", "desc": "Диагональный неон", "cat": "Анимации"},
    {"id": "equalizer", "name": "Эквалайзер", "desc": "Прыгающие столбики", "cat": "Анимации"},
    {"id": "radar", "name": "Радар", "desc": "Развертка с послесвечением", "cat": "Анимации"},
    {"id": "dna", "name": "ДНК", "desc": "Вращающаяся двойная спираль", "cat": "Анимации"},
    {"id": "heart", "name": "Сердце", "desc": "Ровное биение", "cat": "Анимации"},
    {"id": "bounce", "name": "Мяч", "desc": "Отскоки со шлейфом", "cat": "Анимации"},
    {"id": "matrix", "name": "Матрица", "desc": "Потоки иероглифов сверху вниз · бесшовный цикл", "cat": "Анимации"},
    {"id": "stars", "name": "Звёзды", "desc": "Случайное мерцание · бесшовный цикл", "cat": "Анимации"},
    {"id": "fire", "name": "Огонь", "desc": "Живое пламя · бесшовный цикл", "cat": "Анимации"},
    {"id": "storm", "name": "Гроза", "desc": "Тучи, ливень и вспышки молнии · бесшовный цикл", "cat": "Анимации"},
    {"id": "snow", "name": "Снегопад", "desc": "Падающие снежинки · бесшовный цикл", "cat": "Анимации"},
    {"id": "meteor", "name": "Метеоры", "desc": "Звёздное небо и падающие искры", "cat": "Анимации"},
    {"id": "fireflies", "name": "Светлячки", "desc": "Плавающие огоньки · бесшовный цикл", "cat": "Анимации"},
]
PRESETS = SCENES
PRESET_IDS = {p["id"] for p in SCENES}
SCENE_BY_ID = {p["id"]: p for p in SCENES}
# All scenes are seamless periodic loops (no mid-loop reseed/restart).
DYNAMIC: set[str] = set()
STATIC: set[str] = set()

BLACK = (0, 0, 0)


def hsl(h: float, s: float = 1.0, l: float = 0.5) -> tuple[int, int, int]:
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, l, s)
    return int(r * 255), int(g * 255), int(b * 255)


def _clamp(v: float) -> int:
    return 0 if v < 0 else (255 if v > 255 else int(v))


def _mix3(a: tuple[int, int, int], b: tuple[int, int, int], k: float) -> tuple[int, int, int]:
    k = max(0.0, min(1.0, k))
    return (int(a[0] + (b[0] - a[0]) * k), int(a[1] + (b[1] - a[1]) * k), int(a[2] + (b[2] - a[2]) * k))


HW_FRAME_MS = 20  # 50 fps fixed hardware GIF tick (20 ms = 2 centiseconds in GIF89a)
DEFAULT_SPEED = 25
MAX_PANEL_GIF_BYTES = 25_500  # AC6951C dynamic slot limit is 28 KiB (28,672 B)


def _gif_lzw_encode(indices: bytes, mcs: int) -> bytes:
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


def make_palette(frames: list[Image.Image], n_colors: int = 16) -> bytes:
    """Deterministic global palette for a set of RGB frames (independent of playback speed)."""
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


MAX_AC6951C_DELAY_CS = 3000  # 30,000 ms <= 32,767 ms int16_t cap in AC6951C GIF timer (0x1E293E4)


def _encode_gif_raw(frames: list[Image.Image], delay_cs: int | list[int], palette: bytes, use_delta: bool = False) -> bytes:
    """Encode full-frame GIF89a; `delay_cs` may be one delay or a per-frame list."""
    w, h = frames[0].size
    c = max(4, min(32, len(palette) // 3))
    ct_bits = c.bit_length() - 2
    # AC6951C's GIF decoder expects standard 8-bit LZW minimum code size (like Pillow/vendor GIFs);
    # small 2-4 bit LZW streams decode in browsers but render wrong/blank on the physical panel.
    mcs = 8
    pal = list(palette[: c * 3])
    pal_ref = _pal_ref(palette)

    out = bytearray()
    out += b"GIF89a" + struct.pack("<HHBBB", w, h, 0x80 | 0x70 | ct_bits, 0, 0) + bytes(pal)
    out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    if isinstance(delay_cs, (list, tuple)):
        delays_cs = [max(2, min(MAX_AC6951C_DELAY_CS, int(d))) for d in delay_cs]
    else:
        delays_cs = None
        fixed_delay_cs = max(2, min(MAX_AC6951C_DELAY_CS, int(delay_cs)))
    disp_byte = 0x04 if use_delta else 0x08

    lzw_cache: dict[bytes, bytes] = {}
    q_cache: dict[bytes, bytes] = {}
    prev_idx: bytes | None = None

    for fi, fr in enumerate(frames):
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
            lzw = _gif_lzw_encode(sub, mcs)
            lzw_cache[sub] = lzw
        frame_dc = delays_cs[fi] if delays_cs is not None else fixed_delay_cs
        gce = bytes([0x21, 0xF9, 0x04, disp_byte]) + struct.pack("<H", frame_dc) + b"\x00\x00"
        out += gce + struct.pack("<BHHHHB", 0x2C, x0, y0, dw, dh, 0) + lzw

    out.append(0x3B)
    return bytes(out)


def _gif(
    frames: list[Image.Image],
    duration_ms: int = HW_FRAME_MS,
    max_bytes: int = MAX_PANEL_GIF_BYTES,
    palette: bytes | None = None,
) -> bytes:
    """Compact GIF89a encoder with fixed global palette, 1:1 frame retention, and <= 25.5 KB size.

    If ``palette`` is supplied (all scenes pass a fixed palette built from their canonical
    raw frames), colours stay identical at every speed.
    """
    if palette is None:
        palette = make_palette(frames, 16)
    delay_cs = max(2, int(round(duration_ms / 10.0)))
    # Always encode full 64x16 frames (disposal=2): hardware panel cannot composite delta sub-frames.
    return _encode_gif_raw(frames, delay_cs, palette, use_delta=False)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- animated scenes


def _frame(w: int, h: int, bg=BLACK):
    img = Image.new("RGB", (w, h), bg)
    return img, img.load()


def _rainbow(w: int, h: int, seed: int, n: int = 44):
    frames = []
    for t in range(n):
        img, px = _frame(w, h)
        off = t * 360.0 / n
        for y in range(h):
            for x in range(w):
                c = hsl((x * 6 + y * 16 + off) % 360, 0.95, 0.52)
                px[x, y] = c
        frames.append(img)
    return frames, HW_FRAME_MS


def _aurora(w: int, h: int, seed: int):
    n = 24
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h, (2, 4, 10))
        for x in range(w):
            ph = 2 * math.pi * x / w
            y1 = h * 0.42 + 4.2 * math.sin(ph + p) + 2.4 * math.sin(2 * ph - p)
            y2 = h * 0.68 + 3.0 * math.sin(ph * 2 + p * 1.0 + 1.1)
            for y in range(h):
                d1 = abs(y - y1)
                d2 = abs(y - y2)
                k1 = max(0.0, 1.0 - d1 / 4.2) ** 1.6
                k2 = max(0.0, 1.0 - d2 / 3.2) ** 1.8
                if k1 > 0.04 or k2 > 0.04:
                    hue = 138 + 38 * math.sin(ph + p * 1.0) + 70 * k2
                    r, g, b = colorsys.hsv_to_rgb((hue % 360) / 360.0, 0.85, min(1.0, k1 * 0.85 + k2 * 0.6))
                    px[x, y] = (_clamp(r * 255), _clamp(g * 255), _clamp(b * 255))
        frames.append(img)
    return frames, 80


def _plasma(w: int, h: int, seed: int):
    n = 24
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h)
        for y in range(h):
            for x in range(w):
                v = (
                    math.sin(2 * math.pi * x / w * 2 + p)
                    + math.sin(2 * math.pi * y / h + 2 * p)
                    + math.sin(2 * math.pi * (x / w + y / h) + p)
                )
                hue = (v + 3.0) / 6.0 * 320 + 170
                val = 0.42 + 0.4 * (0.5 + 0.5 * math.sin(v * 1.6 + p))
                r, g, b = colorsys.hsv_to_rgb((hue % 360) / 360.0, 0.78, val)
                px[x, y] = (_clamp(r * 255), _clamp(g * 255), _clamp(b * 255))
        frames.append(img)
    return frames, 80


def _spiral(w: int, h: int, seed: int):
    n = 24
    frames = []
    cx, cy = w / 2.0, h / 2.0
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h)
        for y in range(h):
            for x in range(w):
                dx, dy = x - cx, y - cy
                r = math.hypot(dx, dy)
                ang = math.atan2(dy, dx)
                v = math.sin(3 * ang - r * 0.9 + p)
                k = (0.5 + 0.5 * v) ** 2.2
                hue = (r * 22 + (t * 360.0 * 2 / n)) % 360
                c = hsl(hue, 0.95, 0.08 + 0.5 * k)
                px[x, y] = c
        frames.append(img)
    return frames, 70


def _stripes(w: int, h: int, seed: int):
    n = 12
    period = 12
    frames = []
    for t in range(n):
        img, px = _frame(w, h, (6, 8, 14))
        for y in range(h):
            for x in range(w):
                phase = (x + y * 2 + t) % period
                if phase < 5:
                    c = hsl((x * 6 + y * 12 + t * 30) % 360, 1.0, 0.55)
                elif phase < 6:
                    c = hsl((x * 6 + y * 12 + t * 30) % 360, 1.0, 0.25)
                else:
                    c = (6, 8, 14)
                px[x, y] = c
        frames.append(img)
    return frames, 80


def _equalizer(w: int, h: int, seed: int):
    n = 24
    bars = 8
    bw = w // bars
    rnd = random.Random(seed)
    params = [(rnd.choice((1, 2, 3)), rnd.random() * math.pi * 2, rnd.uniform(0.55, 1.0)) for _ in range(bars)]
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h, (4, 6, 10))
        for i in range(bars):
            k, ph, amp = params[i]
            level = 0.5 + 0.5 * math.sin(p * k + ph)
            bh = max(1, int(round((h - 1) * (0.15 + 0.85 * amp * level))))
            for yy in range(bh):
                y = h - 1 - yy
                hue = 140 - 140 * (yy / max(1, h - 1))
                c = hsl(hue, 1.0, 0.55)
                for xx in range(i * bw, i * bw + bw - 1):
                    if xx < w:
                        px[xx, y] = c
            # peak cap
            if bh < h - 1:
                cap = hsl(140 - 140 * (bh / max(1, h - 1)), 0.9, 0.75)
                for xx in range(i * bw, i * bw + bw - 1):
                    if xx < w:
                        px[xx, h - 2 - bh] = cap
        frames.append(img)
    return frames, 80


def _radar(w: int, h: int, seed: int):
    n = 24
    cx, cy = w / 2.0, h / 2.0
    rings = (4.0, 8.0, 12.0, 16.0)
    frames = []
    for t in range(n):
        sweep = 2 * math.pi * t / n
        img, px = _frame(w, h, (0, 6, 4))
        for y in range(h):
            for x in range(w):
                dx, dy = x - cx, y - cy
                r = math.hypot(dx, dy)
                ang = math.atan2(dy, dx)
                d = (sweep - ang) % (2 * math.pi)
                trail = max(0.0, 1.0 - d / (2 * math.pi * 0.75)) ** 2
                base = 0.05
                # «Тихие кольца»: rings stay faintly visible on the LED panel, the sweep
                # is still the brightest element. Only a vertical axis (no horizontal line).
                if any(abs(r - rr) < 0.55 for rr in rings):
                    base = 0.24
                if abs(dx) < 0.55:
                    base = max(base, 0.12)
                val = base + trail * 0.95
                if val > 0.05:
                    px[x, y] = (_clamp(val * 30), _clamp(val * 255), _clamp(val * 130))
        frames.append(img)
    return frames, 70


def _dna(w: int, h: int, seed: int):
    n = 24
    frames = []
    cy = h / 2.0
    amp = h / 2.0 - 2.0
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h, (2, 3, 8))
        for x in range(w):
            a = 2 * math.pi * x / (w / 2.0) + p
            s = math.sin(a)
            c = math.cos(a)
            y1 = int(round(cy + amp * s))
            y2 = int(round(cy - amp * s))
            front = c >= 0
            k1 = 0.95 if front else 0.45
            k2 = 0.45 if front else 0.95
            if 0 <= y1 < h:
                px[x, y1] = (_clamp(40 * k1), _clamp(220 * k1), _clamp(255 * k1))
            if 0 <= y2 < h:
                px[x, y2] = (_clamp(255 * k2), _clamp(70 * k2), _clamp(200 * k2))
            if x % 2 == 0:
                lo, hi = (y1, y2) if y1 <= y2 else (y2, y1)
                for yy in range(lo + 1, hi):
                    px[x, yy] = (80, 100, 130) if (yy + x + t) % 2 == 0 else (40, 52, 70)
        frames.append(img)
    return frames, 80


def _heart_pixels(w: int, h: int) -> list[tuple[int, int]]:
    pts = []
    cx, cy = w / 2.0, h / 2.0
    s = h / 34.0
    for y in range(h):
        for x in range(w):
            nx = (x - cx) / (15 * s)
            ny = -(y - cy) / (15 * s)
            if (nx * nx + ny * ny - 1) ** 3 - nx * nx * ny ** 3 <= 0:
                pts.append((x, y))
    return pts


def _heart(w: int, h: int, seed: int):
    pts = _heart_pixels(w, h)
    n = 16
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        k = 0.62 + 0.38 * math.sin(p) ** 2  # smooth, no jump
        halo = 0.20 + 0.15 * math.sin(p) ** 2
        img, px = _frame(w, h)
        # soft halo
        for (x, y) in pts:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in pts:
                    px[nx, ny] = (int(90 * halo), int(10 * halo), int(26 * halo))
        for (x, y) in pts:
            px[x, y] = (int(255 * k), int(34 * k), int(76 * k))
        frames.append(img)
    return frames, 90


def _bounce(w: int, h: int, seed: int):
    n = 32
    step = 2
    period = 16  # one full bounce every 16 frames -> 2 bounces per loop
    floor = h - 1
    amp = h - 4
    frames = []
    for t in range(n):
        img, px = _frame(w, h)
        # trail
        for back in range(7, 0, -1):
            tt = (t - back) % n
            x = (tt * step) % w
            y = floor - int(round(amp * abs(math.sin(math.pi * ((tt % period) + 0.5) / period))))
            k = 0.55 * (1.0 - back / 8.0)
            c = (int(60 * k), int(220 * k), int(255 * k))
            if 0 <= y < h:
                px[x, y] = c
                if x - 1 >= 0:
                    px[x - 1, y] = c
        x = (t * step) % w
        y = floor - int(round(amp * abs(math.sin(math.pi * ((t % period) + 0.5) / period))))
        for dx, dy in ((0, 0), (1, 0), (0, -1), (1, -1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < w and 0 <= ny < h:
                px[nx, ny] = (230, 250, 255)
        # floor shadow line
        for xx in range(w):
            if px[xx, floor] == BLACK:
                px[xx, floor] = (10, 26, 34)
        frames.append(img)
    return frames, 70


# --------------------------------------------------------------------------- live scenes (re-seeded each cycle)


def _stars(w: int, h: int, seed: int):
    rnd = random.Random(seed)
    n = 20
    stars = []
    for _ in range(rnd.randint(18, 30)):
        x = rnd.randrange(w)
        y = rnd.randrange(h)
        k = rnd.choice((1, 1, 2))  # twinkle cycles per loop -> seamless
        ph = rnd.random() * 2 * math.pi
        base = rnd.uniform(0.45, 1.0)
        hue = rnd.choice((200, 210, 220, 40, 0))  # cool white / warm
        stars.append((x, y, k, ph, base, hue))
    # a few "hero" stars with a small cross glow
    heroes = rnd.sample(stars, min(3, len(stars)))
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h, (2, 4, 12))
        for (x, y, k, ph, base, hue) in stars:
            tw = 0.5 + 0.5 * math.sin(p * k + ph)
            v = base * (0.35 + 0.65 * tw)
            if hue == 0:
                c = (_clamp(255 * v), _clamp(210 * v), _clamp(160 * v))
            elif hue == 40:
                c = (_clamp(255 * v), _clamp(235 * v), _clamp(190 * v))
            else:
                c = (_clamp(hue * v * 0.93), _clamp(hue * v), _clamp(255 * v))
            px[x, y] = c
        for (x, y, k, ph, base, hue) in heroes:
            tw = 0.5 + 0.5 * math.sin(p * k + ph)
            if tw > 0.55:
                dim = (14, 30, 70)
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h and px[nx, ny] == (2, 4, 12):
                        px[nx, ny] = dim
        frames.append(img)
    return frames, 130


def _fire(w: int, h: int, seed: int):
    """Seamless periodic flame: every wave completes an integer number of cycles per loop."""
    rnd = random.Random(seed)
    maxv = 36
    pal = []
    for i in range(maxv + 1):
        k = i / maxv
        if k < 0.35:
            c = (int(k / 0.35 * 220), 0, 0)
        elif k < 0.7:
            c = (255, int((k - 0.35) / 0.35 * 200), 20)
        else:
            c = (255, 200 + int((k - 0.7) / 0.3 * 55), 60 + int((k - 0.7) / 0.3 * 195))
        pal.append(c)

    n = 24
    tongues = []
    for _ in range(max(5, w // 8)):
        cx = rnd.uniform(0, w)
        tw = rnd.uniform(4.5, 9.5)
        th = rnd.uniform(0.55, 0.95)
        k = rnd.choice((1, 1, 2))
        ph = rnd.random() * 2 * math.pi
        tongues.append((cx, tw, th, k, ph))
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h)
        for x in range(w):
            base_heat = 0.22 + 0.18 * math.sin(2 * math.pi * x / 7.0 + p) + 0.12 * math.sin(2 * math.pi * x / 3.0 - p * 2.0 + 0.7)
            for y in range(h):
                yn = (h - 1 - y) / float(max(1, h - 1))
                val = base_heat * (1.0 - yn)
                for cx, tw, th, k, ph in tongues:
                    dx = ((x - cx + w / 2) % w) - w / 2
                    sway = 1.8 * math.sin(p * k + ph) * yn
                    d = abs(dx + sway) / tw
                    reach = th + 0.12 * math.sin(p * k + ph * 1.4)
                    if yn < reach:
                        val += (1.0 - yn / max(0.1, reach)) * math.exp(-d * d * 2.2) * 0.95
                heat = int(max(0, min(1.0, val)) * maxv)
                px[x, y] = pal[heat]
        frames.append(img)
    return frames, 90


# 38 compact Matrix code glyphs (4x4 bitmap): half-width katakana and numerals
# rasterised from the free Matrix-Code font (Rezmason/matrix), filtered to stroke-like
# shapes (no solid blocks). 16 bits per glyph, MSB first, 4 columns x 4 rows.
# At 64x16 they form 16 columns x 4 rows of tiny code marks — the scale at which the
# reference reads as streams of little symbols rather than a few big characters.
_MATRIX_GLYPHS: tuple[tuple[tuple[int, ...], ...], ...] = tuple(
    tuple(tuple((bits >> (15 - (r * 4 + c))) & 1 for c in range(4)) for r in range(4))
    for bits in (
        0b0000111011101110, 0b0000001001100110, 0b0000001010100010, 0b0000000101010100,
        0b0000011101110111, 0b0000111010101100, 0b0000011001001100, 0b0000111011000010,
        0b0100111010100100, 0b0000111001001110, 0b0100111001001110, 0b0000111010101010,
        0b0000011011100100, 0b0000111001100100, 0b0000111010001110, 0b0000111010000100,
        0b0000111001001010, 0b0010111010101110, 0b0010101011000110, 0b0000111011100100,
        0b0000111011000110, 0b0110111001000000, 0b0000111001000000, 0b0000111000001110,
        0b0000111011000010, 0b0000111011001110, 0b0000011000101000, 0b0000111000101110,
        0b0100111011101110, 0b0000111001101110, 0b0000001001101110, 0b0000011001000010,
        0b1110011000101100, 0b0000111001101110, 0b1110101010101110, 0b0100111010000110,
        0b0000101010101100, 0b0000011101000000,
    )
)


def _matrix(w: int, h: int, seed: int):
    """Matrix rain matched to the 64x16 panel and the Rezmason/cmatrix reference.

    When the reference is seen at 64x16, its glyphs are too small to read: what reads as
    "Matrix" is a field of many thin vertical green streaks with bright heads, dark gaps
    and depth. So each 4 px column is a small scrolling stream:
    - 16 columns x 4 px fill the 64 px width; the panel height shows one 32 px texture
      window at a time.
    - A stream = 4 px glyph head (pale mint, tiny 4x4 Matrix-code katakana) + a 6-12 px
      two-pixel tail fading from emerald to deep green, followed by a 16-22 px dark gap.
    - Textures scroll down pixel-by-pixel; columns advance 64 or 96 px per 60-frame loop
      with staggered phases and depth 0.55-1.0. A multiple of 32 px keeps the loop seamless.
    """
    rnd = random.Random(seed)
    n_glyphs = len(_MATRIX_GLYPHS)
    n_steps = 60
    cell_w = 4
    n_cols = max(1, min(16, w // cell_w))
    x_base = (w - n_cols * cell_w) // 2
    strip_h = 32
    bg = (0, 3, 1)

    columns = []
    for _ci in range(n_cols):
        tex = [[bg, bg, bg, bg] for _ in range(strip_h)]
        trail = rnd.choice((6, 8, 8, 10, 12))
        start = rnd.randrange(strip_h)
        # two-pixel streak tail; brightness rises towards the head
        for i in range(trail):
            k = (i + 1) / float(trail)
            c = (int(18 * k), int(75 + 180 * k), int(32 + 65 * k))
            y = (start + i) % strip_h
            tex[y][1] = c
            tex[y][2] = c
        # 4x4 glyph head at the bottom of the tail (the leading cursor)
        head_start = (start + trail) % strip_h
        glyph = _MATRIX_GLYPHS[rnd.randrange(n_glyphs)]
        for gy in range(4):
            y = (head_start + gy) % strip_h
            for gx in range(4):
                if glyph[gy][gx]:
                    tex[y][gx] = (140, 255, 185)
        depth = rnd.choice((1.0, 0.95, 0.82, 0.68, 0.55))
        advance = rnd.choice((2 * strip_h, 2 * strip_h, 3 * strip_h))  # 64 / 96 px per cycle
        off0 = rnd.randrange(strip_h)
        columns.append((tex, depth, advance, off0))

    frames = []
    for t in range(n_steps):
        img, px = _frame(w, h, bg)
        prog = t / float(n_steps)
        for ci, (tex, depth, advance, off0) in enumerate(columns):
            off = int(round((off0 + advance * prog) % strip_h)) % strip_h
            x0 = x_base + ci * cell_w
            for y in range(h):
                row = tex[(y - off) % strip_h]
                for gx in range(4):
                    c = row[gx]
                    if c != bg:
                        xx = x0 + gx
                        if 0 <= xx < w:
                            px[xx, y] = (_clamp(c[0] * depth), _clamp(c[1] * depth), _clamp(c[2] * depth))
        frames.append(img)
    return frames, 60


def _lava(w: int, h: int, seed: int):
    """Seamless lava-lamp metaballs: warm blobs drift and merge on a dark violet backdrop."""
    W, H, N, TAU = w, h, 24, 2 * math.pi
    blobs = [(24, 8, 5.2, 0.0, 1.0), (39, 7, 4.6, 2.2, 1.0), (32, 11, 3.8, 4.0, 1.0),
             (50, 10, 3.0, 1.1, 1.0), (14, 11, 3.0, 3.3, 1.0)]
    frames = []
    for t in range(N):
        ph = TAU * t / N
        img, px = _frame(W, H, (10, 3, 24))
        for y in range(H):
            for x in range(W):
                bgc = (10 + int(8 * y / 15.0), 3, 24 + int(12 * y / 15.0))
                f = 0.0
                for (bx, by, rad, phs, sp) in blobs:
                    cx = bx + 3.0 * math.sin(ph * sp + phs) + 1.5 * math.sin(ph * 2 + phs * 1.7)
                    cy = by + 4.2 * math.cos(ph * sp + phs * 0.7)
                    d2 = (x - cx) ** 2 + (y - cy) ** 2
                    f += (rad * rad) / max(1.0, d2 + 2.0)
                temp = f * (0.9 + 0.25 * (y / 15.0))
                if temp < 0.55:
                    col = bgc
                elif temp < 0.9:
                    col = _mix3((60, 8, 48), (160, 24, 36), (temp - 0.55) / 0.35)
                elif temp < 1.35:
                    col = _mix3((160, 24, 36), (255, 126, 24), (temp - 0.9) / 0.45)
                elif temp < 1.95:
                    col = _mix3((255, 126, 24), (255, 222, 72), (temp - 1.35) / 0.60)
                else:
                    col = (255, 250, 186)
                px[x, y] = col
        # tiny rising embers (periodic over t=0..N-1: 24*2//3 == 16 == H wrap, x is pure sin(ph))
        for i in range(5):
            x = int(round(8 + i * 11 + 2.5 * math.sin(ph + i * 1.1))) % W
            y = H - 1 - ((i * 3 + (t * 2) // 3) % H)
            if 0 <= x < W and 0 <= y < H and px[x, y][0] < 120:
                px[x, y] = (150, 80, 40)
        frames.append(img)
    return frames, 70


def _nebula(w: int, h: int, seed: int):
    """Seamless deep-space nebula: slowly flowing coloured gas clouds and twinkling stars.

    Every multiplier of ``ph`` is an exact integer (1, -1, 2) so frame N == frame 0
    with zero discontinuity at the loop seam.
    """
    W, H, N, TAU = w, h, 24, 2 * math.pi
    rnd = random.Random(seed + 99)
    stars = [(rnd.randrange(W), rnd.randrange(H), rnd.random() * TAU, rnd.choice((1, 2))) for _ in range(22)]
    frames = []
    for t in range(N):
        ph = TAU * t / N
        img, px = _frame(W, H)
        for y in range(H):
            for x in range(W):
                a = math.sin(x * 0.17 + ph + 1.7 * math.sin(y * 0.31 + ph))
                b = math.sin(y * 0.42 - ph + 1.4 * math.sin(x * 0.13 - ph))
                c = math.sin((x * 0.09 + y * 0.23) * 1.3 + 2.0 * ph)
                f = max(0.0, min(1.0, (a * b * 0.55 + c * 0.35 + 1.0) / 2.0)) ** 1.75
                if f < 0.18:
                    col = _mix3((3, 3, 12), (18, 8, 42), f / 0.18)
                elif f < 0.40:
                    col = _mix3((18, 8, 42), (72, 20, 104), (f - 0.18) / 0.22)
                elif f < 0.62:
                    col = _mix3((72, 20, 104), (26, 92, 158), (f - 0.40) / 0.22)
                elif f < 0.80:
                    col = _mix3((26, 92, 158), (58, 160, 206), (f - 0.62) / 0.18)
                else:
                    col = _mix3((58, 160, 206), (180, 235, 255), (f - 0.80) / 0.20)
                px[x, y] = tuple(_clamp(v) for v in col)
                if f > 0.88 and (x + y) % 2 == 0:
                    px[x, y] = (220, 245, 255)
        for (sx, sy, p, sp) in stars:
            k = 0.5 + 0.5 * math.sin(p + sp * ph)
            if k > 0.5:
                px[sx, sy] = (240, 245, 255) if k > 0.82 else (150, 170, 220)
        frames.append(img)
    return frames, 70


def _storm(w: int, h: int, seed: int):
    """Seamless thunderstorm: rolling clouds, downward slanting rain and one slow, clearly visible lightning strike per loop."""
    W, H, N, TAU = w, h, 48, 2 * math.pi
    # One strike per cycle, shown from raw frame 16 and fading through 27 (~25% of the loop).
    strike = {16: 1.0, 17: 1.0, 18: 1.0, 19: 0.92, 20: 0.82, 21: 0.70,
              22: 0.58, 23: 0.47, 24: 0.37, 25: 0.28, 26: 0.20, 27: 0.13}
    main = [(31, 1), (30, 2), (31, 3), (29, 4), (28, 5), (29, 6), (27, 7),
            (26, 8), (27, 9), (25, 10), (24, 11), (25, 12), (24, 13), (23, 14)]
    branches = [
        [(29, 4), (31, 5), (32, 6), (34, 7)],
        [(27, 7), (25, 8), (24, 9), (22, 10)],
    ]
    bolt = main + branches[0] + branches[1]
    # Drops fall down-left by (dx,dy) = (-4,+2) per raw frame. With 48 raw frames both the
    # 16-row vertical wrap and the 64-column horizontal wrap are exact, so the loop is seamless
    # and the downward motion stays slow and readable (no temporal aliasing).
    rnd = random.Random(seed + 7)
    drops = [(rnd.randrange(W), rnd.randrange(H)) for _ in range(28)]
    frames = []
    for t in range(N):
        ph = TAU * t / N
        k = strike.get(t, 0.0)
        img, px = _frame(W, H, (7, 10, 22))
        for y in range(H):
            c = _mix3((7, 10, 22), (34, 44, 68), min(1.0, y / 9.0))
            for x in range(W):
                px[x, y] = c
        # rolling cloud bank (three layers)
        for x in range(W):
            for layer, (base, amp, kx, spd, col) in enumerate((
                    (3.4, 1.6, 0.22, 1, (36, 44, 68)),
                    (4.8, 1.8, 0.17, -1, (52, 62, 90)),
                    (6.0, 1.2, 0.28, 1, (68, 80, 112)))):
                yy = base + amp * math.sin(x * kx + spd * ph + layer * 1.3)
                for y in range(max(0, int(yy - 1)), min(8, int(yy + 1.2))):
                    px[x, y] = _mix3(px[x, y], col, 0.85)
        # lightning: cloud glow first (stronger around the bolt)
        if k > 0:
            for x in range(W):
                near = max(0.0, 1.0 - abs(x - 29) / 26.0) ** 1.6
                for y in range(H - 1):
                    c = px[x, y]
                    g = k * (0.22 + 0.62 * near) * max(0.0, 1.0 - y / 14.0)
                    px[x, y] = (min(255, int(c[0] + 170 * g)),
                                min(255, int(c[1] + 195 * g)),
                                min(255, int(c[2] + 225 * g)))
        # slanted rain: the bright head is lower-left, the dimmer tail points back up-right,
        # so every streak visibly moves downward.
        rain_head = (100, 128, 164) if k == 0 else _mix3((100, 128, 164), (225, 240, 255), 0.55 + 0.45 * k)
        rain_tail = (60, 82, 112) if k == 0 else _mix3((60, 82, 112), (180, 208, 240), 0.5 + 0.5 * k)
        for (x0, y0) in drops:
            y = (y0 + t * 2) % H
            x = (x0 - t * 4) % W
            ty = y - 1
            tx = (x + 1) % W
            if 0 <= ty < H - 2:
                px[tx, ty] = rain_tail
            if y < H - 2:
                px[x, y] = rain_head
        # ground silhouette
        for x in range(W):
            gh = 1 + (1 if (x * 7) % 11 == 0 else 0)
            for y in range(H - gh, H):
                px[x, y] = (4, 6, 12)
        if k > 0:
            # soft one-pixel blue halo around the bolt, then a crisp white core on top
            for (bx, by) in bolt:
                for dx, dy in ((-1, 0), (1, 0), (0, 1)):
                    xx, yy = bx + dx, by + dy
                    if 0 <= xx < W and 1 <= yy < H and (xx, yy) not in bolt:
                        c = px[xx, yy]
                        px[xx, yy] = _mix3(c, (150, 205, 255), 0.25 + 0.35 * k)
            # dimmer afterglow frame: bolt remains visible but bluish; peak frames are pure white
            core = (255, 255, 255) if k >= 0.85 else _mix3((170, 215, 255), (245, 252, 255), k)
            for (bx, by) in bolt:
                if 0 <= bx < W and 0 <= by < H:
                    px[bx, by] = core
        frames.append(img)
    return frames, 70


def _snow(w: int, h: int, seed: int):
    """Seamless periodic snowfall: y wraps over h exactly, x sway is pure periodic sin/cos."""
    rnd = random.Random(seed)
    n = 16
    flakes = []
    for _ in range(rnd.randint(24, 34)):
        x0 = rnd.randrange(w)
        y0 = rnd.randrange(h)
        speed = rnd.choice((1, 1, 2))  # 1 or 2 px/frame; 16 % speed == 0 -> exact y wrap
        phase = rnd.random() * 2 * math.pi
        bright = rnd.uniform(0.55, 1.0)
        amp1 = rnd.uniform(1.6, 3.0)
        amp2 = rnd.uniform(0.6, 1.4)
        flakes.append((x0, y0, speed, phase, bright, amp1, amp2))
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h, (3, 6, 14))
        for (x0, y0, speed, phase, bright, amp1, amp2) in flakes:
            y = (y0 + t * speed) % h
            # Both sinusoids have integer cycles per loop -> exact periodicity with zero snap
            dx = int(round(amp1 * math.sin(p + phase) + amp2 * math.sin(2 * p + phase * 1.7)))
            x = (x0 + dx) % w
            v = int(120 + 135 * bright)
            c = (v, v, min(255, v + 25))
            px[x, y] = c
            if bright > 0.9 and y + 1 < h:
                px[x, y + 1] = (v // 2, v // 2, v // 2 + 10)
        frames.append(img)
    return frames, 110


def _meteor(w: int, h: int, seed: int):
    rnd = random.Random(seed)
    n = 28
    stars = [(rnd.randrange(w), rnd.randrange(h), rnd.choice((1, 2)), rnd.random() * 6.28, rnd.uniform(0.5, 1.0))
             for _ in range(rnd.randint(10, 16))]
    meteors = []
    for _ in range(rnd.randint(2, 3)):
        start_frame = rnd.randrange(n)
        x0 = rnd.randint(8, w + 6)
        speed = rnd.choice((1.0, 1.25, 1.5))
        length = rnd.randint(5, 8)
        meteors.append((start_frame, x0, speed, length))
    frames = []
    for t in range(n):
        img, px = _frame(w, h, (2, 4, 12))
        p = 2 * math.pi * t / n
        for (x, y, k, ph, base) in stars:
            tw = 0.5 + 0.5 * math.sin(p * k + ph)
            v = base * (0.35 + 0.65 * tw)
            px[x, y] = (_clamp(210 * v), _clamp(225 * v), _clamp(255 * v))
        for (sf, x0, speed, length) in meteors:
            dt = (t - sf) % n
            if dt > 11:
                continue
            hx = int(round(x0 - dt * 5 * speed))
            hy = int(round(-1 + dt * 2.1 * speed))
            for k in range(length):
                xx, yy = hx + k, hy - int(k * 0.45)
                if 0 <= xx < w and 0 <= yy < h:
                    f = 1.0 - k / length
                    px[xx, yy] = (_clamp(255 * f), _clamp(250 * f), _clamp(235 * f))
        frames.append(img)
    return frames, 70


def _fireflies(w: int, h: int, seed: int):
    rnd = random.Random(seed)
    n = 24
    flies = []
    for _ in range(rnd.randint(7, 11)):
        cx = rnd.uniform(6, w - 6)
        cy = rnd.uniform(3, h - 3)
        ax = rnd.uniform(3, 10)
        ay = rnd.uniform(1.5, 4)
        fx = rnd.choice((1, 2))
        fy = rnd.choice((1, 2))
        ph = rnd.random() * 6.28
        hue = rnd.choice((70, 90, 140, 170))
        flies.append((cx, cy, ax, ay, fx, fy, ph, hue))
    frames = []
    for t in range(n):
        p = 2 * math.pi * t / n
        img, px = _frame(w, h, (2, 6, 4))
        for (cx, cy, ax, ay, fx, fy, ph, hue) in flies:
            x = int(round(cx + ax * math.sin(p * fx + ph)))
            y = int(round(cy + ay * math.sin(p * fy + ph * 1.7)))
            pulse = 0.55 + 0.45 * math.sin(p * 2 + ph)
            c = hsl(hue, 0.9, 0.55)
            for dx, dy, k in ((0, 0, 1.0), (1, 0, 0.35), (-1, 0, 0.35), (0, 1, 0.35), (0, -1, 0.35)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h:
                    px[nx, ny] = (_clamp(c[0] * k * pulse), _clamp(c[1] * k * pulse), _clamp(c[2] * k * pulse))
        frames.append(img)
    return frames, 100


# --------------------------------------------------------------------------- static scenes


def _gradient(w: int, h: int, seed: int):
    img, px = _frame(w, h)
    for y in range(h):
        for x in range(w):
            hue = (x * 320.0 / max(1, w - 1) + y * 40.0 / max(1, h - 1)) % 360
            px[x, y] = hsl(hue, 1.0, 0.55)
    return img


_BUILDERS: dict[str, Callable] = {
    "aurora": _aurora,
    "plasma": _plasma,
    "spiral": _spiral,
    "stripes": _stripes,
    "equalizer": _equalizer,
    "radar": _radar,
    "dna": _dna,
    "heart": _heart,
    "bounce": _bounce,
    "stars": _stars,
    "fire": _fire,
    "storm": _storm,
    "nebula": _nebula,
    "lava": _lava,
    "matrix": _matrix,
    "snow": _snow,
    "meteor": _meteor,
    "fireflies": _fireflies,
}

_cache: dict[tuple[str, int, int, int, int], dict] = {}
_scene_palette_cache: dict[tuple[str, int, int, int], bytes] = {}


# Human-readable speed anchors: 0..100 -> target cycle duration in seconds.
# 100 = fastest still comfortable to read (~1.2 s), 50 ~2.2 s, 30 ~3.1 s, 5 ~5.6 s,
# 1 = slowest ~7 s. Values are linearly interpolated between anchors (monotonic).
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

MAX_SCENE_PHASES = 80  # keeps every scene GIF <= ~24.6 KB (fits 25.5 KB target / 28 KiB slot)


def anim_cycle_s(speed: float) -> float:
    """Target cycle duration (seconds) for a 0..100 human-readable speed."""
    s = max(1.0, min(100.0, float(speed)))
    pts = ANIM_ANCHORS
    if s <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if s <= x1:
            return y0 + (y1 - y0) * (s - x0) / (x1 - x0)
    return pts[-1][1]


def pick_gif_timing(cycle_ms: float, max_frames: int) -> tuple[int, int, int]:
    """Choose (frames, interval_ms, actual_cycle_ms) for a smooth GIF cycle.

    GIF frame delays come from the GCE in centiseconds and are honored by the panel,
    so we keep many spatial phases (60-84 frames) and slow playback with the delay.
    Delay is at least 20 ms (50 fps hardware pass); frames are capped by the slot.
    Among candidates we prefer the largest phase count that lands within 2% of target.
    """
    best = None
    candidates = []
    for dc in range(2, 255):
        n = int(round(cycle_ms / (dc * 10.0)))
        if n > max_frames:
            continue
        if n < 24:
            break
        actual = n * dc * 10
        err = abs(actual - cycle_ms)
        candidates.append((n, dc, actual, err))
        if n <= 24:
            break
    tol = max(35.0, cycle_ms * 0.02)
    good = [c for c in candidates if c[3] <= tol]
    if good:
        n, dc, actual, _err = max(good, key=lambda c: (c[0], -c[3]))
    else:
        n, dc, actual, _err = min(candidates, key=lambda c: (c[3], -c[0]))
    return n, dc * 10, actual


def _scene_timing(speed: int) -> tuple[int, int]:
    """Return (frames, frame_interval_ms) for a scene at human-readable speed 0..100.

    All speeds now use one transport: a full-frame 64x16 GIF with per-frame GCE delay.
    Every cycle keeps 60-84 phases so motion stays smooth at 100 and at 20 alike;
    slower speeds simply increase the per-frame delay instead of dropping phases or
    switching to the choppy BLE PNG stream.
    """
    s = max(1, min(100, int(speed)))
    n, interval, _actual = pick_gif_timing(anim_cycle_s(s) * 1000.0, MAX_SCENE_PHASES)
    return n, interval


def _resample_frames(frames: list[Image.Image], target_n: int) -> list[Image.Image]:
    if not frames or len(frames) == target_n:
        return frames
    src_n = len(frames)
    # Periodic phase mapping: frame index wraps cleanly modulo src_n so loop seam stays exact.
    return [frames[int(i * src_n / target_n) % src_n] for i in range(target_n)]


def _scene_palette(pid: str, w: int, h: int, seed: int) -> tuple[bytes, list[Image.Image], int]:
    """Fixed palette + canonical raw frames for a scene (independent of playback speed)."""
    key = (pid, w, h, seed)
    raw_frames, base_ms = _BUILDERS[pid](w, h, seed)
    pal = _scene_palette_cache.get(key)
    if pal is None:
        if pid == "matrix":
            # fixed green code-rain palette: background, pale cursor, 4 green trail shades,
            # deep shadow, and a dim mint for far/depth columns (8 colours)
            cols = [(0, 3, 1), (140, 255, 185), (70, 255, 145), (0, 230, 95),
                    (0, 170, 68), (0, 115, 44), (0, 65, 28), (80, 150, 105)]
            pal = bytes(v for c in cols for v in c)
        elif pid == "storm":
            # fixed thunderstorm palette: navy sky and clouds, cool rain, blue halo and a pure-white bolt
            cols = [(4, 6, 12), (7, 10, 22), (20, 28, 46), (30, 40, 62), (40, 52, 78),
                    (52, 64, 92), (66, 80, 110), (84, 100, 132), (60, 82, 112), (100, 128, 164),
                    (132, 162, 198), (110, 140, 180), (150, 185, 225), (188, 218, 246),
                    (225, 240, 255), (255, 255, 255)]
            pal = bytes(v for c in cols for v in c)
        else:
            if pid in ("radar", "nebula", "lava"):
                n_col = 8
            elif pid in ("heart", "bounce", "stars", "snow", "meteor", "fireflies", "storm"):
                n_col = 16
            else:
                n_col = 4
            pal = make_palette(raw_frames, n_col)
        _scene_palette_cache[key] = pal
    return pal, raw_frames, base_ms


def _fit_scene_gif(raw_frames: list[Image.Image], palette: bytes, n: int, interval: int) -> tuple[bytes, int, int]:
    """Keep scene GIFs within the 25.5 KB target: if a slow speed needs too many frames,
    use fewer phases with a proportionally longer delay so the cycle duration stays close."""
    target_ms = n * interval

    def enc(nn: int, iv: int) -> bytes:
        return _gif(_resample_frames(raw_frames, nn), iv, palette=palette)

    data = enc(n, interval)
    if len(data) <= MAX_PANEL_GIF_BYTES:
        return data, n, interval
    best = None
    dc0 = max(2, interval // 10)
    for dc in range(dc0 + 1, dc0 + 15):
        n2 = int(round(target_ms / (dc * 10.0)))
        if n2 < 16 or n2 >= n:
            continue
        d2 = enc(n2, dc * 10)
        if len(d2) <= MAX_PANEL_GIF_BYTES:
            score = (abs(n2 * dc * 10 - target_ms), -n2)
            if best is None or score < best[0]:
                best = (score, d2, n2, dc * 10)
        if n2 <= 24:
            break
    if best is not None:
        return best[1], best[2], best[3]
    return data, n, interval


def build_scene(pid: str, w: int, h: int, speed: int = DEFAULT_SPEED, seed: int = 1) -> dict:
    """Return {data, ext, frame_ms, frames, dynamic, cycle_s, stream}."""
    if pid not in _BUILDERS:
        raise KeyError(pid)
    s = max(0, min(100, int(speed)))
    key = (pid, w, h, s, seed if (pid in DYNAMIC and s > 0) else 0)
    if key in _cache:
        return _cache[key]
    fn = _BUILDERS[pid]
    if pid in STATIC:
        img = fn(w, h, 0)
        out = {"data": _png(img), "ext": "png", "frame_ms": 0, "frames": 1,
               "dynamic": False, "cycle_s": 0.0, "stream": False}
    else:
        raw_seed = seed if pid in DYNAMIC else 0
        palette, raw_frames, base_ms = _scene_palette(pid, w, h, raw_seed)
        if s == 0:
            first = quantize_rgb(raw_frames[0], palette)
            out = {"data": _png(first), "ext": "png", "frame_ms": 0, "frames": 1,
                   "dynamic": False, "cycle_s": 0.0, "stream": False}
        else:
            n, interval = _scene_timing(s)
            data, n2, iv2 = _fit_scene_gif(raw_frames, palette, n, interval)
            out = {
                "data": data,
                "ext": "gif",
                "frame_ms": iv2,
                "frames": n2,
                "dynamic": pid in DYNAMIC,
                "cycle_s": round(n2 * iv2 / 1000.0, 2),
                "stream": False,
            }
    _cache[key] = out
    if len(_cache) > 200:
        _cache.pop(next(iter(_cache)))
    return out


def scene_sprite(pid: str, w: int, h: int, speed: int = DEFAULT_SPEED) -> tuple[bytes, int, int]:
    """Horizontal PNG sprite of all scene frames + playback interval (ms)."""
    out = build_scene(pid, w, h, speed, 1)
    if out["ext"] == "png":
        return out["data"], 1, 0
    im = Image.open(io.BytesIO(out["data"]))
    n = getattr(im, "n_frames", 1)
    sprite = Image.new("RGB", (w * n, h), BLACK)
    for i in range(n):
        im.seek(i)
        sprite.paste(im.convert("RGB"), (i * w, 0))
    return _png(sprite), n, int(out.get("frame_ms") or HW_FRAME_MS)


def scene_stream_pngs(pid: str, w: int, h: int, speed: int = DEFAULT_SPEED, seed: int = 1) -> tuple[list[bytes], int, int]:
    """Individual PNG frames + interval for server-driven slow scene streaming."""
    out = build_scene(pid, w, h, speed, seed)
    im = Image.open(io.BytesIO(out["data"]))
    n = getattr(im, "n_frames", 1)
    frames: list[bytes] = []
    for i in range(n):
        im.seek(i)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "PNG")
        frames.append(buf.getvalue())
    return frames, int(out.get("frame_ms") or HW_FRAME_MS), n


def build(pid: str, w: int, h: int, speed: int = DEFAULT_SPEED, seed: int = 1) -> tuple[bytes, str]:
    out = build_scene(pid, w, h, speed, seed)
    return out["data"], out["ext"]


def preview_gif(pid: str, w: int, h: int, speed: int = DEFAULT_SPEED) -> bytes:
    """Animated preview for <img>: the panel-sized GIF itself."""
    out = build_scene(pid, w, h, speed, 1)
    return out["data"]


def preview_png(pid: str, w: int, h: int) -> bytes:
    out = build_scene(pid, w, h, DEFAULT_SPEED, 1)
    if out["ext"] == "png":
        return out["data"]
    img = Image.open(io.BytesIO(out["data"]))
    img.seek(0)
    fr = img.convert("RGB")
    return _png(fr)

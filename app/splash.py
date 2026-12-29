"""Connection / disconnection splash animations shown on the panel.

Two 64x16 loops sharing one layout, 24 full opaque frames x 100 ms (2.4 s):
  * connect:    four ascending signal bars with a travelling cyan wave and «ОНЛАЙН»
                in green with a white shimmer sweep;
  * disconnect: the bars fade in a reversed dim wave and «ОФФЛАЙН» in amber gets a dark
                sweep, then the panel keeps looping it after BLE is released.
The same GIF goes to the panel and its frames are served as a sprite for the web preview.
"""
from __future__ import annotations

import io
import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import presets as scene_presets

BASE_DIR = Path(__file__).resolve().parent.parent
FONT_PATH = BASE_DIR / "fonts" / "TerminusPixel14-Bold.ttf"

W, H = 64, 16
TEXT = "ОНЛАЙН"
DISCONNECT_TEXT = "ОФФЛАЙН"
FRAMES = 24
FRAME_MS = 100
DURATION_S = FRAMES * FRAME_MS / 1000.0  # 2.4 s
# Temporary brightness floor while the splash plays (then the saved brightness is restored).
MIN_BRIGHTNESS = 60

# Fixed 16-colour palette (power-of-two count is required by the GIF header): black,
# cyan signal shades, green text shades, pale shimmer and pure white.
PALETTE_COLS = [
    (0, 0, 0),
    (0, 30, 46), (0, 70, 104), (0, 115, 155), (0, 160, 200),
    (0, 200, 235), (90, 230, 255), (170, 245, 255),
    (0, 60, 34), (0, 110, 62), (0, 160, 90), (0, 205, 115), (0, 255, 136),
    (205, 255, 235), (170, 255, 210), (255, 255, 255),
]
PALETTE = bytes(v for c in PALETTE_COLS for v in c)
assert len(PALETTE_COLS) == 16

# Disconnect palette: black, dark slate / dim blue signal bars, amber text shades.
DISC_PALETTE_COLS = [
    (0, 0, 0),
    (34, 44, 62), (52, 66, 90), (0, 50, 72), (0, 70, 104), (0, 115, 155), (0, 150, 190),
    (70, 44, 8), (100, 64, 10), (140, 90, 14), (190, 126, 22), (225, 154, 28),
    (255, 176, 32), (255, 214, 130), (255, 236, 190), (255, 255, 255),
]
DISC_PALETTE = bytes(v for c in DISC_PALETTE_COLS for v in c)
assert len(DISC_PALETTE_COLS) == 16

_CY_DIM = (0, 70, 104)
_CY_MID = (0, 115, 155)
_CY_BRIGHT = (0, 200, 235)
_CY_PEAK = (90, 230, 255)
_GREEN = (0, 255, 136)
_PALE = (205, 255, 235)
_WHITE = (255, 255, 255)


def _text_mask(w: int, h: int, text: str = TEXT, centered: bool = False) -> tuple[Image.Image, int, int]:
    """Mask of the pixel-font text and its left ink edge / width (64x16 layout).

    Connect text («ОНЛАЙН», 48 px) sits right of the 12 px signal bars at x=15;
    the wider disconnect text («ОФФЛАЙН», 56 px) is centred on its own.
    """
    font = ImageFont.truetype(str(FONT_PATH), 14)
    tmp = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(tmp)
    bb = d.textbbox((0, 0), text, font=font)
    tw = bb[2] - bb[0]
    tx = (w - tw) // 2 if centered else 15
    ty = (h - (bb[3] - bb[1])) / 2.0 - bb[1] - 0.5
    d.text((tx - bb[0], ty), text, font=font, fill=255)
    return tmp, tx, tw


def build_frames(w: int = W, h: int = H) -> list[Image.Image]:
    """Render the 24 RGB frames of the connection splash (fixed 64x16 layout)."""
    mask_img, tx, tw = _text_mask(W, H)
    mask = mask_img.load()
    bars = ((1, 4), (4, 7), (7, 10), (10, 13))  # (x, height), 2 px wide, ascending
    frames: list[Image.Image] = []
    for t in range(FRAMES):
        p = t / float(FRAMES)
        img = Image.new("RGB", (W, H), (0, 0, 0))
        px = img.load()
        # Travelling light wave over the four signal bars (always at least dimly visible).
        for i, (bx, bh) in enumerate(bars):
            lvl = 0.5 + 0.5 * math.cos(2 * math.pi * (p - i * 0.20))
            if lvl < 0.25:
                col = _CY_DIM
            elif lvl < 0.5:
                col = _CY_MID
            elif lvl < 0.75:
                col = _CY_BRIGHT
            elif lvl < 0.93:
                col = _CY_PEAK
            else:
                col = (255, 255, 255)
            for yy in range(H - bh - 1, H - 1):
                px[bx, yy] = col
                px[bx + 1, yy] = col
        # «ОНЛАЙН» in bright green with a white shimmer band sweeping left to right.
        s = -0.25 + p * 1.5
        for y in range(H):
            for x in range(W):
                if mask[x, y] > 90:
                    u = (x - tx) / float(max(1, tw))
                    hi = max(0.0, 1.0 - abs(u - s) / 0.16)
                    if hi > 0.55:
                        px[x, y] = _WHITE
                    elif hi > 0.22:
                        px[x, y] = _PALE
                    elif hi > 0.08:
                        px[x, y] = (170, 255, 210)
                    else:
                        px[x, y] = _GREEN
        frames.append(img)
    return frames


@lru_cache(maxsize=4)
def build_splash(w: int = W, h: int = H) -> dict:
    """Return {gif, sprite, frames, interval_ms, duration_s} for the connection splash."""
    frames = build_frames(W, H)
    delay_cs = max(2, int(round(FRAME_MS / 10.0)))
    gif = scene_presets._encode_gif_raw(frames, delay_cs, PALETTE, use_delta=False)
    sprite = Image.new("RGB", (W * len(frames), H), (0, 0, 0))
    for i, fr in enumerate(frames):
        sprite.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sprite.save(buf, "PNG")
    return {
        "gif": gif,
        "sprite": buf.getvalue(),
        "frames": len(frames),
        "interval_ms": FRAME_MS,
        "duration_s": DURATION_S,
    }


_DISC_BARS = ((34, 44, 62), (0, 70, 104), (0, 115, 155), (0, 150, 190))
_DISC_AMBER = ((100, 64, 10), (190, 126, 22), (255, 176, 32))


def build_disconnect_frames(w: int = W, h: int = H) -> list[Image.Image]:
    """Render the 24 RGB frames of the disconnect splash (fixed 64x16 layout)."""
    mask_img, tx, tw = _text_mask(W, H, DISCONNECT_TEXT, centered=True)
    mask = mask_img.load()
    frames: list[Image.Image] = []
    for t in range(FRAMES):
        p = t / float(FRAMES)
        img = Image.new("RGB", (W, H), (0, 0, 0))
        px = img.load()
        # «ОФФЛАЙН» centred, in amber, with a dark band sweeping left to right (powering down).
        s = -0.25 + p * 1.5
        for y in range(H):
            for x in range(W):
                if mask[x, y] > 90:
                    u = (x - tx) / float(max(1, tw))
                    dark = max(0.0, 1.0 - abs(u - s) / 0.22)
                    if dark > 0.62:
                        px[x, y] = _DISC_AMBER[0]
                    elif dark > 0.30:
                        px[x, y] = _DISC_AMBER[1]
                    else:
                        px[x, y] = _DISC_AMBER[2]
        frames.append(img)
    return frames


@lru_cache(maxsize=4)
def build_disconnect(w: int = W, h: int = H) -> dict:
    """Return {gif, sprite, frames, interval_ms, duration_s} for the disconnect splash."""
    frames = build_disconnect_frames(W, H)
    delay_cs = max(2, int(round(FRAME_MS / 10.0)))
    gif = scene_presets._encode_gif_raw(frames, delay_cs, DISC_PALETTE, use_delta=False)
    sprite = Image.new("RGB", (W * len(frames), H), (0, 0, 0))
    for i, fr in enumerate(frames):
        sprite.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sprite.save(buf, "PNG")
    return {
        "gif": gif,
        "sprite": buf.getvalue(),
        "frames": len(frames),
        "interval_ms": FRAME_MS,
        "duration_s": DURATION_S,
    }


@lru_cache(maxsize=4)
def build_offline_png(w: int = W, h: int = H) -> bytes:
    """Static centred «ОФФЛАЙН» label (PNG) left on the panel for clock/timer/pomodoro/presets
    while disconnected; the panel is set to minimum brightness for it."""
    mask_img, _tx, _tw = _text_mask(W, H, DISCONNECT_TEXT, centered=True)
    mask = mask_img.load()
    img = Image.new("RGB", (W, H), (0, 0, 0))
    px = img.load()
    for y in range(H):
        for x in range(W):
            if mask[x, y] > 90:
                px[x, y] = (255, 176, 32)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()

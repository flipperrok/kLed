"""Countdown timer rendered on the server with the same crisp 1-bit tabular digits as Clocks.

Uses the single system TerminusPixel16-Bold 16 px strike at every length; lines wider
than the panel scroll horizontally instead of shrinking the font.
"""
from __future__ import annotations

import io

from PIL import Image, ImageDraw

from . import clocks


def _rgb(color) -> tuple[int, int, int]:
    if isinstance(color, tuple):
        return color
    s = str(color or "00ff88").strip().lstrip("#")
    if len(s) != 6:
        s = "00ff88"
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _dim(c: tuple[int, int, int], k: float) -> tuple[int, int, int]:
    return int(c[0] * k), int(c[1] * k), int(c[2] * k)


def format_remaining(sec: int) -> str:
    sec = max(0, int(round(sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def render_running(remaining: int, duration: int, color="00ff88", w: int = 64, h: int = 16,
                   scroll_t: float = 0.0) -> Image.Image:
    col = _rgb(color)
    img = Image.new("RGB", (w, h), (0, 0, 0))
    d = ImageDraw.Draw(img)
    remaining = max(0, int(round(remaining)))
    duration = max(1, int(duration))
    text = format_remaining(remaining)
    long_fmt = len(text) > 5
    strike = clocks.FIXED_STRIKE
    colon_pad = 2 if long_fmt else 3
    clocks._draw_tabular_scrolled(img, text, strike, 1, col, colon_pad=colon_pad, scroll_t=scroll_t)
    # progress bar at the bottom: filled part = time left
    d.rectangle([2, 13, w - 3, 14], fill=_dim(col, 0.28))
    frac = max(0.0, min(1.0, remaining / duration))
    end = 2 + int(round((w - 5) * frac))
    if end >= 2 and remaining > 0:
        d.rectangle([2, 13, end, 14], fill=col)
    return img


def render_fired(color="ff453a", blink_on: bool = True, w: int = 64, h: int = 16) -> Image.Image:
    """Final signal: the timer itself blinks 00:00 (on/off)."""
    if not blink_on:
        return Image.new("RGB", (w, h), (0, 0, 0))
    return render_running(0, 1, color, w, h)


def render_paused(remaining: int, duration: int, color="00ff88", w: int = 64, h: int = 16) -> Image.Image:
    return render_running(remaining, duration, color, w, h)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def frame_png(kind: str, remaining: int = 0, duration: int = 1, color="00ff88",
              w: int = 64, h: int = 16, blink_on: bool = True, scroll_t: float = 0.0) -> bytes:
    if kind == "fired":
        return _png(render_fired(color, blink_on, w, h))
    return _png(render_running(remaining, duration, color, w, h, scroll_t=scroll_t))

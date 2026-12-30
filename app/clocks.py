"""Clock styles designed for this project (server-rendered crisp 1-bit pixel font).

Each style is drawn into the panel-size bitmap using the single bundled Terminus Pixel 16
Bold face at its fixed 16 px strike (1-bit, zero grey AA) with tabular digit cells so digits
stay razor-sharp at any brightness and never shift as seconds tick. If a clock line is
wider than the panel it is scrolled horizontally instead of shrinking the face.
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import fonts as kfonts

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"
FIXED_STRIKE = kfonts.FIXED_FONT_SIZE

CLOCKS = [
    {"id": "minimal", "name": "Минимал", "desc": "Крупные цифры, акцентный цвет"},
    {"id": "seconds", "name": "С секундами", "desc": "ЧЧ:ММ:СС, секунды тикают"},
    {"id": "weekday", "name": "День недели", "desc": "ПН 12:34"},
    {"id": "secondsbar", "name": "Секунды + день", "desc": "ЧЧ:ММ:СС и прогресс дня"},
    {"id": "blink", "name": "Стрелки", "desc": "12 · 34 с мигающим разделителем"},
    {"id": "daybar", "name": "Прогресс дня", "desc": "Время и полоса прожитых суток"},
]
CLOCK_IDS = [c["id"] for c in CLOCKS]
WEEKDAYS = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"]
WEEKDAYS_EN = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]

_font_cache: dict[int, ImageFont.FreeTypeFont] = {}
_glyph_cache: dict[tuple[int, str], tuple[Image.Image, int, int]] = {}
_metrics_cache: dict[int, tuple[int, int, int]] = {}


def _pixel_font(size: int = FIXED_STRIKE) -> ImageFont.FreeTypeFont:
    # One face and one strike everywhere: TerminusPixel16-Bold at 16 px.
    strike = FIXED_STRIKE
    if strike not in _font_cache:
        _font_cache[strike] = ImageFont.truetype(str(FONTS_DIR / "TerminusPixel16-Bold.ttf"), strike)
    return _font_cache[strike]


def _glyph_mask(strike: int, ch: str) -> tuple[Image.Image, int, int]:
    strike = FIXED_STRIKE
    key = (strike, ch)
    hit = _glyph_cache.get(key)
    if hit is not None:
        return hit
    font = _pixel_font(strike)
    tmp = Image.new("L", (32, 32), 0)
    td = ImageDraw.Draw(tmp)
    td.fontmode = "1"
    td.text((4, 4), ch, font=font, fill=255)
    bb = tmp.getbbox()
    if not bb:
        out = (Image.new("L", (1, 1), 0), 0, 0)
    else:
        out = (tmp.crop(bb), bb[1] - 4, bb[3] - 4)
    _glyph_cache[key] = out
    return out


def _strike_metrics(strike: int) -> tuple[int, int, int]:
    strike = FIXED_STRIKE
    hit = _metrics_cache.get(strike)
    if hit is not None:
        return hit
    tops, bots, dws = [], [], []
    for ch in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZПНВТСРЧБ":
        m, t, b = _glyph_mask(strike, ch)
        tops.append(t)
        bots.append(b)
        if ch.isdigit():
            dws.append(m.width)
    out = (min(tops), max(bots), max(dws))
    _metrics_cache[strike] = out
    return out


def _rgb(color) -> tuple[int, int, int]:
    if isinstance(color, tuple):
        return color
    s = str(color or "00ff88").strip().lstrip("#")
    if len(s) != 6:
        s = "00ff88"
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _dim(c: tuple[int, int, int], k: float = 0.28) -> tuple[int, int, int]:
    return int(c[0] * k), int(c[1] * k), int(c[2] * k)


def _time(now: datetime, h24: bool = True, secs: bool = False) -> str:
    hh = now.hour if h24 else (now.hour % 12 or 12)
    s = f"{hh:02d}:{now.minute:02d}"
    if secs:
        s += f":{now.second:02d}"
    return s


def _tabular_items(text: str, strike: int, colon_pad: int):
    t_min, b_max, dig_w = _strike_metrics(strike)
    ink_h = b_max - t_min
    items: list[tuple[str, int, tuple[Image.Image, int] | None]] = []
    for ch in text:
        if ch == " ":
            items.append(("space", 4, None))
        elif ch == ":":
            items.append(("colon", 2 + colon_pad * 2, None))
        elif ch.isdigit():
            m, gt, _ = _glyph_mask(strike, ch)
            items.append(("digit", dig_w, (m, gt)))
        else:
            m, gt, _ = _glyph_mask(strike, ch)
            items.append(("char", m.width, (m, gt)))
    total = 0
    gaps: list[int] = []
    for i, (kind, iw, _) in enumerate(items):
        total += iw
        if i + 1 < len(items):
            nk = items[i + 1][0]
            g = 0 if (kind in ("colon", "space") or nk in ("colon", "space")) else 1
            gaps.append(g)
            total += g
    return items, gaps, total, t_min, b_max


def _tabular_width(text: str, strike: int = FIXED_STRIKE, colon_pad: int = 2) -> int:
    return _tabular_items(text, strike, colon_pad)[2]


def _draw_tabular(
    img: Image.Image,
    text: str,
    strike: int,
    y_top: int,
    col: tuple[int, int, int],
    *,
    colon_vis: bool = True,
    colon_pad: int = 2,
    scroll_offset: int = 0,
) -> None:
    """Draw 1-bit pixel text with fixed-width digit cells (centered; scrolls if wider)."""
    w = img.width
    d = ImageDraw.Draw(img)
    items, gaps, total, t_min, b_max = _tabular_items(text, strike, colon_pad)
    ink_h = b_max - t_min

    if total <= w:
        x = (w - total) // 2
    else:
        span = total - w
        x = -max(0, min(span, int(scroll_offset)))
    y_base = y_top - t_min
    mid_y = y_top + ink_h // 2
    for i, (kind, iw, data) in enumerate(items):
        if kind == "digit" and data is not None:
            m, gt = data
            dx = x + (iw - m.width) // 2
            img.paste(col, (dx, y_base + gt), m)
        elif kind == "char" and data is not None:
            m, gt = data
            img.paste(col, (x, y_base + gt), m)
        elif kind == "colon" and colon_vis:
            cx = x + colon_pad
            d.rectangle([cx, mid_y - 3, cx + 1, mid_y - 2], fill=col)
            d.rectangle([cx, mid_y + 1, cx + 1, mid_y + 2], fill=col)
        x += iw + (gaps[i] if i < len(gaps) else 0)


def _draw_tabular_scrolled(
    img: Image.Image,
    text: str,
    strike: int,
    y_top: int,
    col: tuple[int, int, int],
    *,
    colon_vis: bool = True,
    colon_pad: int = 2,
    scroll_t: float = 0.0,
) -> None:
    total = _tabular_width(text, strike, colon_pad)
    off = 0
    if total > img.width:
        off = kfonts.pingpong_offset(total - img.width, scroll_t)
    _draw_tabular(img, text, strike, y_top, col, colon_vis=colon_vis,
                  colon_pad=colon_pad, scroll_offset=off)


def render_frame(style: str, now: datetime, w: int = 64, h: int = 16,
                 color: str = "00ff88", h24: bool = True, lang: str = "en",
                 scroll_t: float = 0.0) -> Image.Image:
    col = _rgb(color)
    img = Image.new("RGB", (w, h), (0, 0, 0))
    d = ImageDraw.Draw(img)

    if style == "minimal":
        _draw_tabular_scrolled(img, _time(now, h24), FIXED_STRIKE, (h - 10) // 2, col, colon_pad=3, scroll_t=scroll_t)

    elif style == "seconds":
        _draw_tabular_scrolled(img, _time(now, h24, True), FIXED_STRIKE, (h - 10) // 2, col, colon_pad=2, scroll_t=scroll_t)

    elif style == "weekday":
        days = WEEKDAYS if str(lang).lower() == "ru" else WEEKDAYS_EN
        s = f"{days[now.weekday()]} {_time(now, h24)}"
        _draw_tabular_scrolled(img, s, FIXED_STRIKE, (h - 10) // 2, col, colon_pad=2, scroll_t=scroll_t)

    elif style == "secondsbar":
        _draw_tabular_scrolled(img, _time(now, h24, True), FIXED_STRIKE, 1, col, colon_pad=2, scroll_t=scroll_t)
        d.rectangle([2, h - 3, w - 3, h - 2], fill=_dim(col, 0.25))
        frac = (now.hour * 3600 + now.minute * 60 + now.second) / 86400.0
        end = 2 + max(1, int(round((w - 5) * frac)))
        d.rectangle([2, h - 3, end, h - 2], fill=col)

    elif style == "blink":
        _draw_tabular_scrolled(
            img,
            _time(now, h24),
            FIXED_STRIKE,
            (h - 10) // 2,
            col,
            colon_vis=(now.second % 2 == 0),
            colon_pad=3,
            scroll_t=scroll_t,
        )

    elif style == "daybar":
        _draw_tabular_scrolled(img, _time(now, h24), FIXED_STRIKE, 1, col, colon_pad=2, scroll_t=scroll_t)
        d.rectangle([2, h - 3, w - 3, h - 2], fill=_dim(col, 0.25))
        frac = (now.hour * 3600 + now.minute * 60 + now.second) / 86400.0
        end = 2 + max(1, int(round((w - 5) * frac)))
        d.rectangle([2, h - 3, end, h - 2], fill=col)

    else:
        _draw_tabular_scrolled(img, _time(now, h24), FIXED_STRIKE, (h - 10) // 2, col, colon_pad=3, scroll_t=scroll_t)

    return img


def frame_png(style: str, now: datetime, w: int = 64, h: int = 16,
              color: str = "00ff88", h24: bool = True, lang: str = "en",
              scroll_t: float = 0.0) -> bytes:
    buf = io.BytesIO()
    render_frame(style, now, w, h, color, h24, lang, scroll_t=scroll_t).save(buf, "PNG", optimize=True)
    return buf.getvalue()


def clock_gif(style: str, start: datetime, w: int = 64, h: int = 16,
              color: str = "00ff88", h24: bool = True, seconds: int = 60, lang: str = "en") -> bytes:
    """60 frames, one per second starting at `start`, played at 1000 ms per frame."""
    frames = [render_frame(style, start + timedelta(seconds=i), w, h, color, h24, lang, scroll_t=float(i))
              for i in range(seconds)]
    buf = io.BytesIO()
    frames[0].save(
        buf,
        "GIF",
        save_all=True,
        append_images=frames[1:],
        duration=1000,
        loop=0,
        optimize=False,
    )
    return buf.getvalue()

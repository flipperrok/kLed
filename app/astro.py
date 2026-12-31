"""Astronomy & daylight mode: offline NOAA sunrise/sunset, daylight delta & 12x12 pixel Moon phase.

Uses the city coordinates already selected in «Погода» (``weather.load_state()["city"]``) and
the configured timezone from ``settings.json`` — zero external API calls, works 100% offline.

Builds a seamless 3-screen animated 64x16 GIF (~13.4 s loop @ 140 ms):
  1) Sunrise & Sunset (animated horizon sun + ↑ HH:MM / ↓ HH:MM);
  2) Daylight duration & daily gain/loss (sun-arc icon + compact 5ч58м / +3м or +45с in 5x6 telemetry);
  3) 12x12 spherical pixel Moon with twinkling stars + illumination % & phase label.
"""
from __future__ import annotations

import io
import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

from . import fonts as kfonts, presets as scene_presets

W, H = 64, 16
FRAME_MS = 140
SCREEN_FRAMES = 32  # legacy default (4.48 s per screen)
DEFAULT_SCREEN_SEC = 8.0
MIN_SCREEN_SEC = 2.0
MAX_SCREEN_SEC = 120.0


def clamp_screen_sec(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return DEFAULT_SCREEN_SEC
    if x <= 0:
        return DEFAULT_SCREEN_SEC
    return round(max(MIN_SCREEN_SEC, min(MAX_SCREEN_SEC, x)), 1)
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATE_FILE = DATA_DIR / "astro.json"

BLACK = (0, 0, 0)

# Crisp 5x6 1-bit pixel font for 2-row stacked 64x16 telemetry:
# y=0 clear (1 px) + row 1 y=1..6 (6 px) + gap y=7..8 (2 px) + row 2 y=9..14 (6 px) + y=15 clear (1 px).
TINY_5X6: dict[str, list[str]] = {
    "0": ["01110", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00110", "01000", "10000", "11111"],
    "3": ["11110", "00001", "01110", "00001", "10001", "01110"],
    "4": ["00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "10001", "01110"],
    "6": ["01110", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000"],
    "8": ["01110", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "01110"],
    ":": ["000", "010", "000", "000", "010", "000"],
    ".": ["00", "00", "00", "00", "11", "11"],
    "+": ["00000", "00100", "00100", "11111", "00100", "00100"],
    "-": ["00000", "00000", "00000", "11111", "00000", "00000"],
    "−": ["00000", "00000", "00000", "11111", "00000", "00000"],
    "—": ["00000", "00000", "00000", "11111", "00000", "00000"],
    "%": ["11001", "11010", "00100", "01011", "10011", "00000"],
    "↑": ["00100", "01110", "10101", "00100", "00100", "00100"],
    "↓": ["00100", "00100", "00100", "10101", "01110", "00100"],
    " ": ["00", "00", "00", "00", "00", "00"],
    "ч": ["00000", "10001", "10001", "01111", "00001", "00001"],
    "м": ["00000", "10001", "11011", "10101", "10001", "10001"],
    "и": ["0000", "1001", "1011", "1101", "1001", "1001"],
    "н": ["0000", "1001", "1001", "1111", "1001", "1001"],
    "с": ["0000", "0111", "1000", "1000", "1000", "0111"],
    "е": ["0000", "0110", "1001", "1111", "1000", "0111"],
    "к": ["0000", "1001", "1010", "1100", "1010", "1001"],
    "А": ["01110", "10001", "10001", "11111", "10001", "10001"],
    "Б": ["11110", "10000", "11110", "10001", "10001", "11110"],
    "В": ["11110", "10001", "11110", "10001", "10001", "11110"],
    "Д": ["00110", "01010", "01010", "01010", "11111", "10001"],
    "Е": ["11111", "10000", "11110", "10000", "10000", "11111"],
    "Л": ["00111", "01001", "10001", "10001", "10001", "10001"],
    "Н": ["10001", "10001", "11111", "10001", "10001", "10001"],
    "О": ["01110", "10001", "10001", "10001", "10001", "01110"],
    "П": ["11111", "10001", "10001", "10001", "10001", "10001"],
    "Р": ["11110", "10001", "11110", "10000", "10000", "10000"],
    "С": ["01110", "10001", "10000", "10000", "10001", "01110"],
    "Т": ["11111", "00100", "00100", "00100", "00100", "00100"],
    "У": ["10001", "10001", "01111", "00001", "10001", "01110"],
    "Ч": ["10001", "10001", "01111", "00001", "00001", "00001"],
    "Ы": ["10001", "10001", "11101", "10011", "10011", "11101"],
    "Ь": ["10000", "10000", "11110", "10001", "10001", "11110"],
    "Я": ["01111", "10001", "01111", "00101", "01001", "10001"],
    "A": ["01110", "10001", "10001", "11111", "10001", "10001"],
    "B": ["11110", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01110", "10001", "10000", "10000", "10001", "01110"],
    "D": ["11110", "10001", "10001", "10001", "10001", "11110"],
    "E": ["11111", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01110", "10000", "10111", "10001", "10001", "01110"],
    "H": ["10001", "10001", "11111", "10001", "10001", "10001"],
    "I": ["01110", "00100", "00100", "00100", "00100", "01110"],
    "J": ["00111", "00010", "00010", "00010", "10010", "01100"],
    "K": ["10001", "10010", "11100", "10100", "10010", "10001"],
    "L": ["10000", "10000", "10000", "10000", "10000", "11111"],
    "M": ["10001", "11011", "10101", "10001", "10001", "10001"],
    "N": ["10001", "11001", "10101", "10011", "10001", "10001"],
    "O": ["01110", "10001", "10001", "10001", "10001", "01110"],
    "P": ["11110", "10001", "11110", "10000", "10000", "10000"],
    "Q": ["01110", "10001", "10001", "10101", "10010", "01101"],
    "R": ["11110", "10001", "11110", "10100", "10010", "10001"],
    "S": ["01111", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100"],
    "U": ["10001", "10001", "10001", "10001", "10001", "01110"],
    "V": ["10001", "10001", "10001", "10001", "01010", "00100"],
    "W": ["10001", "10001", "10001", "10101", "11011", "10001"],
    "X": ["10001", "01010", "00100", "01010", "10001", "10001"],
    "Y": ["10001", "01010", "00100", "00100", "00100", "00100"],
    "Z": ["11111", "00001", "00010", "00100", "01000", "11111"],
    "h": ["10000", "10000", "11110", "10001", "10001", "10001"],
    "m": ["00000", "11010", "10101", "10101", "10101", "10101"],
    "i": ["010", "010", "000", "010", "010", "010"],
    "n": ["0000", "1110", "1001", "1001", "1001", "1001"],
    "s": ["0000", "0111", "1000", "0110", "0001", "1110"],
    "d": ["00001", "00001", "01111", "10001", "10001", "01111"],
    "e": ["0000", "0110", "1001", "1111", "1000", "0111"],
    "c": ["0000", "0111", "1000", "1000", "1000", "0111"],
}
# Complete Cyrillic uppercase coverage for full (non-abbreviated) labels; missing
# lowercase letters fall back to their uppercase glyphs in _tiny_glyph().
TINY_5X6.update({
    "Г": ["11111", "10000", "10000", "10000", "10000", "10000"],
    "Ж": ["10101", "10101", "01110", "10101", "10101", "10101"],
    "З": ["01110", "10001", "00110", "00001", "10001", "01110"],
    "И": ["10001", "10011", "10101", "11001", "10001", "10001"],
    "Й": ["01010", "10001", "10011", "10101", "11001", "10001"],
    "К": ["10001", "10010", "11100", "10100", "10010", "10001"],
    "М": ["10001", "11011", "10101", "10001", "10001", "10001"],
    "Ф": ["00100", "01110", "10101", "10101", "01110", "00100"],
    "Х": ["10001", "01010", "00100", "01010", "10001", "10001"],
    "Ц": ["10001", "10001", "10001", "10001", "11111", "00001"],
    "Ш": ["10101", "10101", "10101", "10101", "10101", "11111"],
    "Щ": ["10101", "10101", "10101", "10101", "11111", "00001"],
    "Ъ": ["11100", "00100", "00100", "01110", "10001", "01110"],
    "Э": ["01110", "10001", "00111", "10001", "10001", "01110"],
    "Ю": ["10001", "10001", "11011", "10101", "10101", "11011"],
    "Ё": ["01010", "11111", "10000", "11110", "10000", "11111"],
})


def load_state() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:  # noqa: BLE001
        raw = {}
    out = {"active": bool(raw.get("active", False)), "screen_sec": clamp_screen_sec(raw.get("screen_sec")),
           "last_key": str(raw.get("last_key") or "")}
    for k in ("last_attempt", "last_push"):
        try:
            out[k] = float(raw.get(k) or 0.0)
        except (TypeError, ValueError):
            out[k] = 0.0
    return out


def save_state(st: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _tiny_glyph(ch: str) -> list[str]:
    g = TINY_5X6.get(ch)
    if g is None:
        g = TINY_5X6.get(ch.upper(), TINY_5X6[" "])
    return g


def _tiny_text_width(text: str) -> int:
    if not text:
        return 0
    return sum(len(_tiny_glyph(ch)[0]) for ch in text) + max(0, len(text) - 1)


TINY_TEXT_X = 16  # 12x12 icon ends at x=14; x=15 stays blank, text gets 47 px (x=16..62)


def _draw_tiny(im: Image.Image, x: int, y: int, text: str, col: tuple[int, int, int],
               scroll_offset: int = 0) -> int:
    """Draw one static 5x6 telemetry line inside the safe frame (never scrolls)."""
    px = im.load()
    total = _tiny_text_width(text)
    cx = x
    for ch in text:
        g = _tiny_glyph(ch)
        gw = len(g[0])
        for ry, row in enumerate(g):
            dy = y + ry
            if 1 <= dy < H - 1:
                for rx, bit in enumerate(row):
                    if bit == "1" and max(1, x) <= cx + rx < W - 1:
                        px[cx + rx, dy] = col
        cx += gw + 1
    return total


def draw_tiny_line(im: Image.Image, x: int, y: int, text: str, col: tuple[int, int, int],
                   step: int = 0, frame_ms: int = FRAME_MS, speed: float = kfonts.SCROLL_SPEED) -> int:
    """Draw a static 5x6 telemetry line (Astro never scrolls; labels fit x=16..62)."""
    return _draw_tiny(im, x, y, text, col)


def compute_sun_day(lat: float, lon: float, d: date, tz_name: str) -> dict:
    """NOAA solar calculator: returns sunrise/sunset HH:MM and exact daylight seconds."""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("Europe/Moscow")
    n = d.timetuple().tm_yday
    days_in_yr = 366.0 if (d.year % 4 == 0 and (d.year % 100 != 0 or d.year % 400 == 0)) else 365.0
    gamma = 2.0 * math.pi / days_in_yr * (n - 1)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.001480 * math.sin(3.0 * gamma)
    )
    lat_r = math.radians(max(-89.8, min(89.8, float(lat))))
    zenith = math.radians(90.833)
    denom = math.cos(lat_r) * math.cos(decl)
    cos_ha = 2.0 if abs(denom) < 1e-9 else ((math.cos(zenith) / denom) - math.tan(lat_r) * math.tan(decl))
    tz_off_min = (datetime(d.year, d.month, d.day, 12, 0, tzinfo=tz).utcoffset() or timedelta(0)).total_seconds() / 60.0

    if cos_ha > 1.0:
        return {"sunrise": "—", "sunset": "—", "day_s": 0.0, "polar": "polar_night"}
    if cos_ha < -1.0:
        return {"sunrise": "—", "sunset": "—", "day_s": 86400.0, "polar": "polar_day"}

    ha_deg = math.degrees(math.acos(cos_ha))
    sr_min = 720.0 - 4.0 * (float(lon) + ha_deg) - eqtime + tz_off_min
    ss_min = 720.0 - 4.0 * (float(lon) - ha_deg) - eqtime + tz_off_min
    day_s = max(0.0, (ss_min - sr_min) * 60.0)

    def fmt_hm(m_val: float) -> str:
        mm = int(round(m_val)) % 1440
        return f"{mm // 60:02d}:{mm % 60:02d}"

    return {"sunrise": fmt_hm(sr_min), "sunset": fmt_hm(ss_min), "day_s": day_s, "polar": None}


def compute_moon(dt: Optional[datetime] = None, lang: str = "en") -> dict:
    """Synodic lunar phase fraction [0..1), illumination %, age and localized phase names."""
    ru = str(lang or "en").strip().lower() == "ru"
    if dt is None:
        dt_utc = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt_utc = dt.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt.astimezone(timezone.utc)

    # Reference astronomical new moon: 2000-01-06 18:14:00 UTC
    ref = datetime(2000, 1, 6, 18, 14, 0, tzinfo=timezone.utc)
    synodic = 29.530588853
    days = (dt_utc - ref).total_seconds() / 86400.0
    phase = (days % synodic) / synodic
    age = phase * synodic
    illum = int(round((1.0 - math.cos(2.0 * math.pi * phase)) * 50.0))

    # Full UI names are kept for labels/web; the 5x6 panel line uses compact full words
    # (no abbreviations, no scrolling) that always fit x=16..62.
    if phase < 0.035 or phase >= 0.965:
        name = "4-я четверть" if ru else "New Moon"
        short = "Новая" if ru else "New Moon"
    elif phase < 0.215:
        name = "Молодая Луна" if ru else "Waxing Crescent"
        short = "Молодая" if ru else "Crescent"
    elif phase < 0.285:
        name = "1-я четверть" if ru else "First Quarter"
        short = "Первая" if ru else "First"
    elif phase < 0.465:
        name = "Растущая Луна" if ru else "Waxing Gibbous"
        short = "Растущая" if ru else "Gibbous"
    elif phase < 0.535:
        name = "2-я четверть" if ru else "Full Moon"
        short = "Полная" if ru else "Full"
    elif phase < 0.715:
        name = "Убывающая Луна" if ru else "Waning Gibbous"
        short = "Убывает" if ru else "Waning"
    elif phase < 0.785:
        name = "3-я четверть" if ru else "Last Quarter"
        short = "Третья" if ru else "Last"
    else:
        name = "Старая Луна" if ru else "Waning Crescent"
        short = "Старая" if ru else "Old Moon"

    return {
        "phase": round(phase, 4),
        "illum": max(0, min(100, illum)),
        "age_days": round(age, 1),
        "name": name,
        "short": short,
    }


def render_moon_12(phase: float) -> Image.Image:
    """Render a 12x12 spherical pixel-art Moon matching ``phase`` in [0..1)."""
    im = Image.new("RGBA", (12, 12), (0, 0, 0, 0))
    px = im.load()
    cx, cy, r = 5.5, 5.5, 5.35
    theta = float(phase) * 2.0 * math.pi
    sx = math.sin(theta)
    sz = -math.cos(theta)
    craters = {(4, 3), (7, 4), (8, 5), (5, 7), (6, 8), (3, 6)}
    for y in range(12):
        for x in range(12):
            dx = x - cx
            dy = y - cy
            d2 = dx * dx + dy * dy
            if d2 > r * r:
                continue
            dz = math.sqrt(max(0.0, r * r - d2))
            dot = dx * sx + dz * sz
            rim = d2 >= (r - 1.05) ** 2
            if dot > 0.12:
                if (x, y) in craters:
                    px[x, y] = (206, 194, 142, 255)
                elif rim:
                    px[x, y] = (232, 222, 172, 255)
                else:
                    px[x, y] = (250, 242, 196, 255)
            else:
                px[x, y] = (46, 54, 84, 255) if rim else (22, 27, 44, 255)
    return im


def moon_icon_png(phase: float, scale: int = 6) -> bytes:
    bg = Image.new("RGB", (16, 16), (8, 10, 14))
    m = render_moon_12(phase)
    bg.paste(m, (2, 2), m)
    bg.putpixel((14, 2), (170, 195, 255))
    bg.putpixel((1, 13), (120, 145, 220))
    out = bg.resize((16 * scale, 16 * scale), Image.NEAREST)
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


def format_day_compact(day_s: int, lang: str = "en", polar: Optional[str] = None) -> str:
    """Compact 5x6 daylight duration label that always fits the panel (no scrolling).

    RU: «5ч58м», «58м» for sub-hour days, «24ч00м»/«00ч00м» for polar day/night.
    EN: «5h58m», «58m», «24h00m»/«00h00m».
    """
    ru = str(lang or "en").strip().lower() == "ru"
    if polar == "polar_day":
        return "24ч00м" if ru else "24h00m"
    if polar == "polar_night":
        return "00ч00м" if ru else "00h00m"
    dh = int(day_s) // 3600
    dm = (int(day_s) % 3600) // 60
    if ru:
        return f"{dh}ч{dm:02d}м" if dh else f"{dm}м"
    return f"{dh}h{dm:02d}m" if dh else f"{dm}m"


def format_delta_compact(delta_s: int, lang: str = "en") -> str:
    """Compact 5x6 daily daylight change label that always fits the panel.

    RU: «+3м», «−2м», «0м», seconds «+45с»/«−45с».
    EN: «+3m», «-2m», «0m», seconds «+45s»/«-45s».
    """
    ru = str(lang or "en").strip().lower() == "ru"
    if int(delta_s) == 0:
        return "0м" if ru else "0m"
    sign = "+" if int(delta_s) > 0 else ("−" if ru else "-")
    ad = abs(int(delta_s))
    if ad < 60:
        return f"{sign}{ad}с" if ru else f"{sign}{ad}s"
    dmin = int(round(ad / 60.0))
    return f"{sign}{dmin}м" if ru else f"{sign}{dmin}m"


def get_summary(city: dict, tz_name: str = "Europe/Moscow", now: Optional[datetime] = None, lang: str = "en") -> dict:
    ru = str(lang or "en").strip().lower() == "ru"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("Europe/Moscow")
    now_local = now.astimezone(tz) if (now and now.tzinfo) else (now.replace(tzinfo=tz) if now else datetime.now(tz))
    d_today = now_local.date()
    d_prev = d_today - timedelta(days=1)

    lat = float(city.get("lat", 55.7558))
    lon = float(city.get("lon", 37.6173))
    sun_today = compute_sun_day(lat, lon, d_today, tz_name)
    sun_prev = compute_sun_day(lat, lon, d_prev, tz_name)

    day_s = int(round(sun_today["day_s"]))
    delta_s = int(round(sun_today["day_s"] - sun_prev["day_s"]))
    day_str = panel_day = format_day_compact(day_s, lang, sun_today["polar"])
    delta_str = panel_delta = format_delta_compact(delta_s, lang)

    moon = compute_moon(now_local, lang)
    return {
        "lang": "ru" if ru else "en",
        "city": {"name": city.get("name", "Москва" if ru else "Moscow"), "country": city.get("country", ""), "lat": lat, "lon": lon},
        "date": d_today.isoformat(),
        "sunrise": sun_today["sunrise"],
        "sunset": sun_today["sunset"],
        "polar": sun_today["polar"],
        "day_length_s": day_s,
        "day_length": day_str,
        "panel_day": panel_day,
        "delta_s": delta_s,
        "delta": delta_str,
        "panel_delta": panel_delta,
        "moon": moon,
    }


def _screen_sun_times(summary: dict, step: int) -> Image.Image:
    """Screen 1: Animated horizon sun icon + ↑ Sunrise / ↓ Sunset."""
    im = Image.new("RGB", (W, H), BLACK)
    d = ImageDraw.Draw(im)
    px = im.load()
    # Gentle breathing sun rays
    glow = 0.72 + 0.28 * math.sin(step * 2.0 * math.pi / 16.0)
    ray_c = (int(255 * glow), int(210 * glow), int(85 * glow))
    for y in range(6, 12):
        for x in range(2, 14):
            if (x - 7.5) ** 2 + (y - 10.5) ** 2 <= 4.3 ** 2:
                px[x, y] = (255, 196, 64)
    d.line([(2, 11), (13, 11)], fill=(255, 120, 48))
    d.line([(4, 13), (11, 13)], fill=(80, 135, 220))
    for rx, ry in ((7, 3), (8, 3), (3, 5), (12, 5)):
        px[rx, ry] = ray_c

    sr = summary["sunrise"]
    ss = summary["sunset"]
    ru = summary.get("lang") == "ru"
    if summary["polar"] == "polar_day":
        draw_tiny_line(im, TINY_TEXT_X, 1, "ПОЛЯРНЫЙ" if ru else "POLAR", (255, 210, 80), step)
        draw_tiny_line(im, TINY_TEXT_X, 9, "ДЕНЬ" if ru else "DAY", (255, 170, 60), step)
    elif summary["polar"] == "polar_night":
        draw_tiny_line(im, TINY_TEXT_X, 1, "ПОЛЯРНАЯ" if ru else "POLAR", (110, 155, 255), step)
        draw_tiny_line(im, TINY_TEXT_X, 9, "НОЧЬ" if ru else "NIGHT", (85, 125, 220), step)
    else:
        draw_tiny_line(im, TINY_TEXT_X, 1, f"↑ {sr}", (255, 206, 80), step)
        draw_tiny_line(im, TINY_TEXT_X, 9, f"↓ {ss}", (255, 124, 72), step)
    return im


def _screen_daylight(summary: dict, step: int) -> Image.Image:
    """Screen 2: Sun-arc daylight icon + compact day length (5ч58м) & delta (+3м)."""
    im = Image.new("RGB", (W, H), BLACK)
    px = im.load()
    d = ImageDraw.Draw(im)
    # Dashed golden daylight arc + orbiting sun dot (kept inside safe box x=1..15, y=1..14)
    for i in range(11):
        ang = math.pi * (0.12 + 0.76 * i / 10.0)
        ax = int(round(7.5 - math.cos(ang) * 5.2))
        ay = int(round(11.0 - math.sin(ang) * 6.8))
        if 1 <= ax < 16 and 1 <= ay < 15 and i % 2 == 0:
            px[ax, ay] = (120, 100, 46)
    d.line([(2, 12), (13, 12)], fill=(70, 95, 145))
    prog = 0.20 + 0.60 * (0.5 + 0.5 * math.sin(step * 2.0 * math.pi / 32.0))
    sang = math.pi * (0.12 + 0.76 * prog)
    sx = int(round(7.5 - math.cos(sang) * 5.2))
    sy = int(round(11.0 - math.sin(sang) * 6.8))
    for dy in range(-1, 2):
        for dx in range(-1, 2):
            if abs(dx) + abs(dy) <= 1 and 1 <= sx + dx < 16 and 1 <= sy + dy < 12:
                px[sx + dx, sy + dy] = (255, 220, 95) if (dx == 0 and dy == 0) else (255, 175, 55)

    draw_tiny_line(im, TINY_TEXT_X, 1, summary["panel_day"], (255, 214, 102), step)
    dcol = (55, 235, 145) if summary["delta_s"] >= 0 else (255, 130, 70)
    draw_tiny_line(im, TINY_TEXT_X, 9, summary["panel_delta"], dcol, step)
    return im


def _screen_moon(summary: dict, step: int) -> Image.Image:
    """Screen 3: 12x12 spherical pixel Moon + twinkling stars + illumination % & phase."""
    im = Image.new("RGB", (W, H), BLACK)
    moon = summary["moon"]
    m12 = render_moon_12(moon["phase"])
    im.paste(m12, (2, 2), m12)
    px = im.load()
    for idx, (sx, sy) in enumerate(((14, 2), (1, 13), (14, 12))):
        s = 0.45 + 0.55 * math.sin(step * 2.0 * math.pi / 16.0 + idx * 2.1)
        px[sx, sy] = (int(150 * s), int(180 * s), int(255 * s))

    draw_tiny_line(im, TINY_TEXT_X, 1, f"{moon['illum']}%", (245, 238, 190), step)
    draw_tiny_line(im, TINY_TEXT_X, 9, moon.get("short") or moon.get("name") or "", (135, 175, 255), step)
    return im


def build_media(city: dict, tz_name: str = "Europe/Moscow", now: Optional[datetime] = None, lang: str = "en",
                screen_sec: Optional[float] = None) -> dict:
    summary = get_summary(city, tz_name, now, lang)
    sec = clamp_screen_sec(screen_sec)
    per_screen = max(4, int(round(sec * 1000.0 / FRAME_MS)))
    frames: list[Image.Image] = []
    for k in range(per_screen):
        frames.append(_screen_sun_times(summary, k))
    for k in range(per_screen):
        frames.append(_screen_daylight(summary, k))
    for k in range(per_screen):
        frames.append(_screen_moon(summary, k))

    delay_cs = max(2, int(round(FRAME_MS / 10.0)))
    pal = scene_presets.make_palette(frames, 24)
    gif = scene_presets._encode_gif_raw(frames, delay_cs, pal, use_delta=False)

    sp = Image.new("RGB", (W * len(frames), H), BLACK)
    for i, fr in enumerate(frames):
        sp.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sp.save(buf, "PNG")
    moon = summary["moon"]
    if summary.get("lang") == "ru":
        label = f"астрономия · {summary['city']['name']} · {moon['name']} ({moon['illum']}%) · день {summary['panel_day']} ({summary['delta']})"
    else:
        label = f"astronomy · {summary['city']['name']} · {moon['name']} ({moon['illum']}%) · day {summary['panel_day']} ({summary['delta']})"
    return {
        "gif": gif,
        "sprite": buf.getvalue(),
        "frames": len(frames),
        "interval_ms": FRAME_MS,
        "screen_s": per_screen * FRAME_MS / 1000.0,
        "screen_sec": sec,
        "summary": summary,
        "label": label,
    }

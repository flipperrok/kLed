"""Air quality (AQI / PM2.5), UV index & geomagnetic Kp space-weather mode.

Uses the city coordinates selected in «Погода» for Open-Meteo Air Quality (zero API keys)
and NOAA SWPC Planetary K-index JSON feed for geomagnetic storms (Kp 0..9, G1..G5).

Renders a seamless 3-screen animated 64x16 GIF (~11.8 s loop @ 140 ms) with the compact
5x6 pixel font strictly inside the 1-pixel safe frame (x = 1..62, y = 1..14):
  1) Air Quality: animated leaf & particles + EAQI & PM2.5;
  2) UV Index: pulsing sun + UV index & hazard level;
  3) Geomagnetic Kp: Earth with pulsing magnetic field arcs + Kp reading & 9-segment bar.
"""
from __future__ import annotations

import asyncio
import io
import json
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

import httpx
from PIL import Image

from . import astro, fonts as kfonts, presets as scene_presets

W, H = 64, 16
FRAME_MS = 140
SCREEN_FRAMES = 28  # 28 * 140 ms = 3.92 s per screen (84 frames = 11.76 s loop)
CACHE_TTL = 30 * 60
ERROR_RETRY_S = 60

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATE_FILE = DATA_DIR / "eco.json"

BLACK = (0, 0, 0)
COL_GREEN = (55, 235, 145)
COL_YELLOW = (255, 208, 66)
COL_ORANGE = (255, 142, 52)
COL_RED = (255, 78, 68)

# Extend Astro's verified 5x6 pixel font with Latin & Cyrillic letters for AQI/PM/UV/Kp/HA
GLYPHS_5X6: dict[str, list[str]] = dict(astro.TINY_5X6)
GLYPHS_5X6.update({
    "A": ["01110", "10001", "10001", "11111", "10001", "10001"],
    "B": ["11110", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01110", "10001", "10000", "10000", "10001", "01110"],
    "D": ["11110", "10001", "10001", "10001", "10001", "11110"],
    "E": ["11111", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01110", "10000", "10111", "10001", "10001", "01110"],
    "H": ["10001", "10001", "11111", "10001", "10001", "10001"],
    "I": ["01110", "00100", "00100", "00100", "00100", "01110"],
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
    "p": ["0000", "1110", "1001", "1110", "1000", "1000"],
    "m": ["00000", "10001", "11011", "10101", "10001", "10001"],
    "/": ["00001", "00010", "00100", "01000", "10000", "00000"],
    "°": ["0110", "1001", "0110", "0000", "0000", "0000"],
    "Г": ["11111", "10000", "10000", "10000", "10000", "10000"],
    "Ж": ["10101", "10101", "01110", "10101", "10101", "10101"],
    "З": ["01110", "10001", "00110", "00001", "10001", "01110"],
    "И": ["10001", "10011", "10101", "11001", "10001", "10001"],
    "К": ["10001", "10010", "11100", "10100", "10010", "10001"],
    "М": ["10001", "11011", "10101", "10001", "10001", "10001"],
    "Ф": ["01110", "10101", "10101", "01110", "00100", "00100"],
    "Х": ["10001", "01010", "00100", "01010", "10001", "10001"],
    "Ш": ["10101", "10101", "10101", "10101", "10101", "11111"],
})

_cache: dict[str, dict] = {}
_kp_cache: dict[str, object] = {"fetched_at": 0.0, "kp": None}
_lock = threading.Lock()


def load_state() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:  # noqa: BLE001
        raw = {}
    out = {"active": bool(raw.get("active", False)), "last_key": str(raw.get("last_key") or "")}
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


def _glyph_5x6(ch: str) -> list[str]:
    g = GLYPHS_5X6.get(ch)
    if g is None:
        g = GLYPHS_5X6.get(ch.upper(), GLYPHS_5X6[" "])
    return g


def _text_width_5x6(text: str) -> int:
    if not text:
        return 0
    return sum(len(_glyph_5x6(ch)[0]) for ch in text) + max(0, len(text) - 1)


ECO_TEXT_X = 16  # 12px icon/art ends by x=14; x=15 stays blank, text gets 47 px (x=16..62)


def draw_5x6(im: Image.Image, x: int, y: int, text: str, col: tuple[int, int, int],
             scroll_offset: int = 0) -> int:
    """Draw static 5x6 text strictly inside the safe panel area (x = 1..62, y = 1..14)."""
    px = im.load()
    total = _text_width_5x6(text)
    cx = x
    for ch in text:
        g = _glyph_5x6(ch)
        gw = len(g[0])
        for ry, row in enumerate(g):
            dy = y + ry
            if 1 <= dy < H - 1:
                for rx, bit in enumerate(row):
                    if bit == "1" and max(1, x) <= cx + rx < W - 1:
                        px[cx + rx, dy] = col
        cx += gw + 1
    return total


def draw_5x6_line(im: Image.Image, x: int, y: int, text: str, col: tuple[int, int, int],
                  step: int = 0, frame_ms: int = FRAME_MS, speed: float = kfonts.SCROLL_SPEED) -> int:
    """Draw a static 5x6 telemetry line (Eco never scrolls; labels fit x=16..62)."""
    return draw_5x6(im, x, y, text, col)


def _get_json(url: str, timeout: float = 8.0):
    r = httpx.get(url, headers={"User-Agent": "kLed/0.13 (+eco mode)"}, timeout=timeout, follow_redirects=True)
    r.raise_for_status()
    return r.json()


def _is_ru(lang: str) -> bool:
    return str(lang or "en").strip().lower() == "ru"


def classify_aqi(eaqi: Optional[int], lang: str = "en") -> tuple[str, str, tuple[int, int, int]]:
    """Return (full label for UI, compact full-word panel label <=47 px, colour)."""
    ru = _is_ru(lang)
    if eaqi is None:
        return ("Нет данных" if ru else "No data", "Нет" if ru else "No data", (160, 170, 190))
    v = int(eaqi)
    if v <= 25:
        return ("Отличный" if ru else "Excellent", "Отличный" if ru else "Great", COL_GREEN)
    if v <= 50:
        return ("Хороший" if ru else "Good", "Хороший" if ru else "Good", COL_GREEN)
    if v <= 75:
        return ("Умеренный" if ru else "Moderate", "Умеренно" if ru else "Moderate", COL_YELLOW)
    if v <= 100:
        return ("Средний" if ru else "Fair", "Средний" if ru else "Fair", COL_ORANGE)
    return ("Плохой" if ru else "Poor", "Плохой" if ru else "Poor", COL_RED)


def classify_uv(uv: Optional[float], lang: str = "en") -> tuple[str, str, tuple[int, int, int]]:
    """Return (full label for UI, compact full-word panel label <=47 px, colour)."""
    ru = _is_ru(lang)
    if uv is None:
        return ("Нет данных" if ru else "No data", "Нет" if ru else "No data", (160, 170, 190))
    v = float(uv)
    if v < 3.0:
        return ("Низкий" if ru else "Low", "Низкий" if ru else "Low", COL_GREEN)
    if v < 6.0:
        return ("Умеренный" if ru else "Moderate", "Умеренно" if ru else "Moderate", COL_YELLOW)
    if v < 8.0:
        return ("Высокий" if ru else "High", "Высокий" if ru else "High", COL_ORANGE)
    return ("Опасный" if ru else "Extreme", "Опасный" if ru else "Extreme", COL_RED)


def classify_kp(kp: Optional[float], lang: str = "en") -> tuple[str, str, tuple[int, int, int]]:
    """Return (full label for UI, compact full-word panel label <=47 px, colour)."""
    ru = _is_ru(lang)
    if kp is None:
        return ("Нет данных" if ru else "No data", "Нет" if ru else "No data", (160, 170, 190))
    v = float(kp)
    if v < 4.0:
        return ("Спокойно" if ru else "Quiet", "Спокойно" if ru else "Quiet", COL_GREEN)
    if v < 5.0:
        return ("Возмущённо" if ru else "Unsettled", "Волнение" if ru else "Active", COL_YELLOW)
    if v < 6.0:
        return ("Магнитная буря G1" if ru else "Storm G1", "Буря G1" if ru else "Storm G1", COL_ORANGE)
    if v < 7.0:
        return ("Магнитная буря G2" if ru else "Storm G2", "Буря G2" if ru else "Storm G2", COL_RED)
    if v < 8.0:
        return ("Сильная буря G3" if ru else "Strong storm G3", "Буря G3" if ru else "Storm G3", COL_RED)
    return ("Шторм G4+" if ru else "Storm G4+", "Буря G4+" if ru else "Storm 4+", COL_RED)


def _fetch_air_sync(lat: float, lon: float) -> dict:
    qs = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "european_aqi,us_aqi,pm2_5,pm10,uv_index",
    })
    raw = _get_json("https://air-quality-api.open-meteo.com/v1/air-quality?" + qs)
    cur = raw.get("current") or {}

    def _f(k: str) -> Optional[float]:
        try:
            return float(cur[k]) if cur.get(k) is not None else None
        except (TypeError, ValueError):
            return None

    eaqi_f = _f("european_aqi")
    usaqi_f = _f("us_aqi")
    return {
        "eaqi": None if eaqi_f is None else int(round(eaqi_f)),
        "us_aqi": None if usaqi_f is None else int(round(usaqi_f)),
        "pm2_5": None if _f("pm2_5") is None else round(float(_f("pm2_5")), 1),
        "pm10": None if _f("pm10") is None else round(float(_f("pm10")), 1),
        "uv": None if _f("uv_index") is None else round(float(_f("uv_index")), 1),
    }


def _fetch_kp_sync() -> Optional[float]:
    raw = _get_json("https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json", timeout=8.0)
    if not isinstance(raw, list) or not raw:
        return None
    for row in reversed(raw[-16:]):
        val = None
        if isinstance(row, dict):
            val = row.get("Kp") if row.get("Kp") is not None else row.get("kp")
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            val = row[1]
        try:
            f = float(val)
            if 0.0 <= f <= 9.5:
                return round(min(9.0, max(0.0, f)), 1)
        except (TypeError, ValueError):
            continue
    return None


def _fetch_all_sync(city: dict, lang: str = "en") -> dict:
    ru = _is_ru(lang)
    lat = float(city.get("lat", 55.7558))
    lon = float(city.get("lon", 37.6173))
    now = time.time()

    air: dict = {"eaqi": None, "us_aqi": None, "pm2_5": None, "pm10": None, "uv": None}
    air_err = ""
    try:
        air = _fetch_air_sync(lat, lon)
    except Exception as e:  # noqa: BLE001
        air_err = str(e)

    kp_val: Optional[float] = None
    with _lock:
        kp_age = now - float(_kp_cache.get("fetched_at") or 0.0)
        cached_kp = _kp_cache.get("kp")
    if cached_kp is not None and kp_age < CACHE_TTL:
        kp_val = float(cached_kp)
    else:
        try:
            kp_val = _fetch_kp_sync()
            if kp_val is not None:
                with _lock:
                    _kp_cache["fetched_at"] = now
                    _kp_cache["kp"] = kp_val
        except Exception:  # noqa: BLE001
            if cached_kp is not None:
                kp_val = float(cached_kp)

    if air["eaqi"] is None and kp_val is None and air_err:
        raise RuntimeError(air_err)

    aqi_title, aqi_short, _ = classify_aqi(air["eaqi"], lang)
    uv_title, uv_short, _ = classify_uv(air["uv"], lang)
    kp_title, kp_short, _ = classify_kp(kp_val, lang)
    return {
        "fetched_at": now,
        "lang": "ru" if ru else "en",
        "city": {"name": city.get("name", "Москва" if ru else "Moscow"), "country": city.get("country", ""), "lat": lat, "lon": lon},
        "eaqi": air["eaqi"],
        "us_aqi": air["us_aqi"],
        "aqi_label": aqi_title,
        "aqi_short": aqi_short,
        "pm2_5": air["pm2_5"],
        "pm10": air["pm10"],
        "uv": air["uv"],
        "uv_label": uv_title,
        "uv_short": uv_short,
        "kp": kp_val,
        "kp_label": kp_title,
        "kp_short": kp_short,
        "stale": False,
    }


async def get_summary(city: dict, force: bool = False, lang: str = "en") -> dict:
    lang = "ru" if _is_ru(lang) else "en"
    ru = lang == "ru"
    ck = f"{float(city.get('lat', 55.7558)):.3f},{float(city.get('lon', 37.6173)):.3f}|{lang}"
    now = time.time()
    with _lock:
        ent = _cache.get(ck)
    if ent and not force and (now - float(ent.get("fetched_at") or 0)) < CACHE_TTL and ent.get("data"):
        return dict(ent["data"])
    if ent and not force and (now - float(ent.get("last_fail_at") or 0)) < ERROR_RETRY_S and ent.get("data"):
        d = dict(ent["data"])
        d["stale"] = True
        return d
    try:
        data = await asyncio.to_thread(_fetch_all_sync, city, lang)
    except Exception:  # noqa: BLE001
        if ent and ent.get("data"):
            d = dict(ent["data"])
            d["stale"] = True
            return d
        # Safe offline fallback so panel/UI never breaks without internet
        no_net = "Нет сети" if ru else "No network"
        no_net_panel = "Нет сети" if ru else "Offline"
        return {
            "fetched_at": now,
            "lang": lang,
            "city": {"name": city.get("name", "Москва" if ru else "Moscow"), "country": city.get("country", "")},
            "eaqi": None, "us_aqi": None, "aqi_label": no_net, "aqi_short": no_net_panel,
            "pm2_5": None, "pm10": None,
            "uv": None, "uv_label": no_net, "uv_short": no_net_panel,
            "kp": None, "kp_label": no_net, "kp_short": no_net_panel,
            "stale": True,
        }
    with _lock:
        _cache[ck] = {"fetched_at": now, "data": data, "last_fail_at": 0.0}
    return dict(data)


def summary_key(s: dict) -> str:
    c = s.get("city") or {}
    return "|".join(str(x) for x in (c.get("lat"), c.get("lon"), s.get("eaqi"), s.get("pm2_5"), s.get("uv"), s.get("kp"), s.get("lang", "en")))


def _screen_aqi(summary: dict, step: int) -> Image.Image:
    im = Image.new("RGB", (W, H), BLACK)
    px = im.load()
    eaqi = summary.get("eaqi")
    pm = summary.get("pm2_5")
    _, _, col = classify_aqi(eaqi, summary.get("lang", "en"))
    hi = (min(255, col[0] + 95), min(255, col[1] + 40), min(255, col[2] + 65))
    st_col = (max(20, col[0] // 2), max(40, int(col[1] * 0.65)), max(20, col[2] // 2))
    leaf = (
        ".....GGGG...",
        "...GGGGGGG..",
        "..GGGGLLGGG.",
        ".GGGGLLGGGG.",
        ".GGGLLGGGGG.",
        ".GGLLGGGGGG.",
        ".GLLGGGGGG..",
        "..LGGGGGG...",
        "..LLGGGG....",
        ".SS.........",
        "S...........",
    )
    for ry, row in enumerate(leaf):
        for rx, ch in enumerate(row):
            if ch == "G":
                px[2 + rx, 2 + ry] = col
            elif ch == "L":
                px[2 + rx, 2 + ry] = hi
            elif ch == "S":
                px[2 + rx, 2 + ry] = st_col
    # Breeze particles drifting strictly inside x=11..14, y=10..13 (x=15 stays clear of text)
    bx = 11 + (step % 4)
    if 1 <= bx <= 14:
        px[bx, 11] = (120, 230, 255)
    bx2 = 10 + ((step + 2) % 4)
    if 1 <= bx2 <= 14:
        px[bx2, 13] = (70, 175, 225)

    l1 = f"AQI {eaqi}" if eaqi is not None else "AQI —"
    if pm is not None:
        pm_txt = f"{int(round(pm))}" if pm >= 100 else f"{pm:.1f}"
        l2 = f"PM {pm_txt}"
    else:
        l2 = "PM —"
    draw_5x6_line(im, ECO_TEXT_X, 1, l1, col, step)
    draw_5x6_line(im, ECO_TEXT_X, 9, l2, (185, 222, 206), step)
    return im


def _screen_uv(summary: dict, step: int) -> Image.Image:
    im = Image.new("RGB", (W, H), BLACK)
    px = im.load()
    uv = summary.get("uv")
    title, short, col = classify_uv(uv, summary.get("lang", "en"))
    cx, cy = 8, 8
    for dy in range(-3, 4):
        for dx in range(-3, 4):
            d2 = dx * dx + dy * dy
            if d2 <= 2:
                px[cx + dx, cy + dy] = (255, 248, 192)
            elif d2 <= 6:
                px[cx + dx, cy + dy] = (255, 198, 56)
    ang = step * 2.0 * math.pi / 14.0
    for idx, (dx, dy) in enumerate(((0, -5), (0, 5), (-5, 0), (5, 0), (-4, -4), (4, -4), (-4, 4), (4, 4))):
        k = 0.52 + 0.48 * (0.5 + 0.5 * math.sin(ang + (0.0 if idx < 4 else math.pi)))
        px[cx + dx, cy + dy] = (int(col[0] * k), int(col[1] * k), int(col[2] * k))

    if summary.get("lang") == "ru":
        l1 = f"УФ {uv:.1f}" if uv is not None else "УФ —"
    else:
        l1 = f"UV {uv:.1f}" if uv is not None else "UV —"
    draw_5x6_line(im, ECO_TEXT_X, 1, l1, col, step)
    draw_5x6_line(im, ECO_TEXT_X, 9, short, (214, 210, 184), step)
    return im


def _screen_kp(summary: dict, step: int) -> Image.Image:
    im = Image.new("RGB", (W, H), BLACK)
    px = im.load()
    kp = summary.get("kp")
    _, _, col = classify_kp(kp, summary.get("lang", "en"))
    # 7x7 Earth centered at (8, 8) + pulsing magnetosphere arcs inside x=2..14, y=3..13
    for dy in range(-3, 4):
        for dx in range(-3, 4):
            if dx * dx + dy * dy <= 7:
                is_land = ((dx + dy) in (-1, 0, 2)) and abs(dy) <= 2
                px[8 + dx, 8 + dy] = (54, 208, 124) if is_land else (46, 134, 245)
    arc_col = COL_RED if (kp is not None and kp >= 5.0) else (COL_YELLOW if (kp is not None and kp >= 4.0) else (88, 220, 255))
    pulse = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(step * 2.0 * math.pi / 14.0))
    pc = (int(arc_col[0] * pulse), int(arc_col[1] * pulse), int(arc_col[2] * pulse))
    for ax, ay in ((3, 5), (2, 7), (2, 8), (2, 9), (3, 11), (13, 5), (14, 7), (14, 8), (14, 9), (13, 11), (4, 3), (12, 3), (4, 13), (12, 13)):
        px[ax, ay] = pc

    l1 = f"Kp {kp:.1f}" if kp is not None else "Kp —"
    draw_5x6_line(im, ECO_TEXT_X, 1, l1, col, step)
    # 9-segment Kp scale bar at x = 19..53, y = 10..14 (strictly inside y=1..14, x=1..62)
    lit = 0 if kp is None else max(1, min(9, int(round(kp))))
    for b in range(1, 10):
        bx = 19 + (b - 1) * 4
        bcol = COL_GREEN if b <= 3 else (COL_YELLOW if b == 4 else (COL_ORANGE if b == 5 else COL_RED))
        if b <= lit:
            for yy in range(10, 15):
                px[bx, yy] = bcol
                px[bx + 1, yy] = bcol
                px[bx + 2, yy] = bcol
        else:
            px[bx, 14] = (38, 44, 58)
            px[bx + 1, 14] = (38, 44, 58)
            px[bx + 2, 14] = (38, 44, 58)
    return im


def build_media_from_summary(summary: dict) -> dict:
    frames: list[Image.Image] = []
    for k in range(SCREEN_FRAMES):
        frames.append(_screen_aqi(summary, k))
    for k in range(SCREEN_FRAMES):
        frames.append(_screen_uv(summary, k))
    for k in range(SCREEN_FRAMES):
        frames.append(_screen_kp(summary, k))

    delay_cs = max(2, int(round(FRAME_MS / 10.0)))
    pal = scene_presets.make_palette(frames, 24)
    gif = scene_presets._encode_gif_raw(frames, delay_cs, pal, use_delta=False)

    sp = Image.new("RGB", (W * len(frames), H), BLACK)
    for i, fr in enumerate(frames):
        sp.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sp.save(buf, "PNG")
    ru = summary.get("lang") == "ru"
    city_nm = (summary.get("city") or {}).get("name") or ("Город" if ru else "City")
    eaqi = summary.get("eaqi")
    kp = summary.get("kp")
    if ru:
        label = f"экология · {city_nm} · AQI {eaqi if eaqi is not None else '—'} · Kp {kp if kp is not None else '—'}"
    else:
        label = f"ecology · {city_nm} · AQI {eaqi if eaqi is not None else '—'} · Kp {kp if kp is not None else '—'}"
    return {
        "gif": gif,
        "sprite": buf.getvalue(),
        "frames": len(frames),
        "interval_ms": FRAME_MS,
        "summary": summary,
        "label": label,
    }

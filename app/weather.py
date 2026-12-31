"""Weather mode: Open-Meteo forecast by city + animated 64x16 weather GIF rendering.

Two alternating screens in one seamless 13.44 s GIF (48 frames per screen @ 140 ms):
  A) animated current weather icon + current temperature in compact 14 px TerminusPixel16-Bold;
  B) exact same animated current weather icon (pixel-for-pixel) + today's max/min in colour-coded 12 px TerminusPixel16-Bold.
Weather text is centred and never scrolls; extreme ranges drop degree signs to fit.
Every icon is animated (16 phases, ~2.2 s loop).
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

from PIL import Image, ImageDraw, ImageFont

from . import fonts as kfonts, presets as scene_presets

BASE_DIR = Path(__file__).resolve().parent.parent
FONT_TEMP_PATH = BASE_DIR / "fonts" / "TerminusPixel16-Bold.ttf"
FONT_RANGE_PATH = BASE_DIR / "fonts" / "TerminusPixel16-Bold.ttf"

W, H = 64, 16
FRAME_MS = 140
ICON_PHASES = 16
SCREEN_CYCLES = 3
SCREEN_FRAMES = ICON_PHASES * SCREEN_CYCLES
TOTAL_FRAMES = SCREEN_FRAMES * 2
DURATION_S = TOTAL_FRAMES * FRAME_MS / 1000.0
DEFAULT_SCREEN_SEC = 8.0
MIN_SCREEN_SEC = 2.0
MAX_SCREEN_SEC = 120.0
CACHE_TTL = 30 * 60
ERROR_RETRY_S = 60

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATE_FILE = DATA_DIR / "weather.json"

# --------------------------------------------------------------------------- cities

def _c(cid: str, name: str, country: str, group: str, lat: float, lon: float, popular: bool = False) -> dict:
    return {"id": cid, "name": name, "country": country, "group": group,
            "lat": round(lat, 4), "lon": round(lon, 4), "popular": popular}


CITIES: list[dict] = [
    # Россия
    _c("ru-moscow", "Москва", "Россия", "Россия", 55.7558, 37.6173, True),
    _c("ru-spb", "Санкт-Петербург", "Россия", "Россия", 59.9343, 30.3351, True),
    _c("ru-novosibirsk", "Новосибирск", "Россия", "Россия", 55.0084, 82.9357, True),
    _c("ru-yekaterinburg", "Екатеринбург", "Россия", "Россия", 56.8389, 60.6057, True),
    _c("ru-kazan", "Казань", "Россия", "Россия", 55.7963, 49.1088, True),
    _c("ru-nizhny", "Нижний Новгород", "Россия", "Россия", 56.3269, 44.0059),
    _c("ru-chelyabinsk", "Челябинск", "Россия", "Россия", 55.1644, 61.4368),
    _c("ru-samara", "Самара", "Россия", "Россия", 53.1959, 50.1002),
    _c("ru-omsk", "Омск", "Россия", "Россия", 54.9885, 73.3242),
    _c("ru-rostov", "Ростов-на-Дону", "Россия", "Россия", 47.2357, 39.7015),
    _c("ru-ufa", "Уфа", "Россия", "Россия", 54.7388, 55.9721),
    _c("ru-krasnoyarsk", "Красноярск", "Россия", "Россия", 56.0153, 92.8932),
    _c("ru-voronezh", "Воронеж", "Россия", "Россия", 51.6720, 39.1843),
    _c("ru-perm", "Пермь", "Россия", "Россия", 58.0105, 56.2502),
    _c("ru-volgograd", "Волгоград", "Россия", "Россия", 48.7080, 44.5133),
    _c("ru-krasnodar", "Краснодар", "Россия", "Россия", 45.0355, 38.9753, True),
    _c("ru-saratov", "Саратов", "Россия", "Россия", 51.5336, 46.0343),
    _c("ru-tyumen", "Тюмень", "Россия", "Россия", 57.1522, 65.5272),
    _c("ru-tolyatti", "Тольятти", "Россия", "Россия", 53.5303, 49.3461),
    _c("ru-sochi", "Сочи", "Россия", "Россия", 43.5855, 39.7231, True),
    _c("ru-irkutsk", "Иркутск", "Россия", "Россия", 52.2870, 104.3050),
    _c("ru-vladivostok", "Владивосток", "Россия", "Россия", 43.1155, 131.8855, True),
    _c("ru-khabarovsk", "Хабаровск", "Россия", "Россия", 48.4827, 135.0838),
    _c("ru-yaroslavl", "Ярославль", "Россия", "Россия", 57.6261, 39.8845),
    _c("ru-makhachkala", "Махачкала", "Россия", "Россия", 42.9764, 47.5024),
    _c("ru-tomsk", "Томск", "Россия", "Россия", 56.4846, 84.9482),
    _c("ru-orenburg", "Оренбург", "Россия", "Россия", 51.7682, 55.0969),
    _c("ru-kemerovo", "Кемерово", "Россия", "Россия", 55.3550, 86.0869),
    _c("ru-ulyanovsk", "Ульяновск", "Россия", "Россия", 54.3142, 48.4031),
    _c("ru-barnaul", "Барнаул", "Россия", "Россия", 53.3548, 83.7699),
    _c("ru-ryazan", "Рязань", "Россия", "Россия", 54.6269, 39.6916),
    _c("ru-penza", "Пенза", "Россия", "Россия", 53.1959, 45.0183),
    _c("ru-liptsk", "Липецк", "Россия", "Россия", 52.6031, 39.5708),
    _c("ru-kaliningrad", "Калининград", "Россия", "Россия", 54.7104, 20.4522, True),
    _c("ru-murmansk", "Мурманск", "Россия", "Россия", 68.9585, 33.0827),
    _c("ru-arkhangelsk", "Архангельск", "Россия", "Россия", 64.5393, 40.5184),
    _c("ru-simferopol", "Симферополь", "Россия", "Россия", 44.9521, 34.1024),
    _c("ru-sevastopol", "Севастополь", "Россия", "Россия", 44.6167, 33.5254),
    _c("ru-stavropol", "Ставрополь", "Россия", "Россия", 45.0428, 41.9734),
    _c("ru-tver", "Тверь", "Россия", "Россия", 56.8587, 35.9176),
    _c("ru-belgorod", "Белгород", "Россия", "Россия", 50.5977, 36.5858),
    _c("ru-surgut", "Сургут", "Россия", "Россия", 61.2500, 73.4167),
    _c("ru-yakutsk", "Якутск", "Россия", "Россия", 62.0355, 129.6755),
    _c("ru-norilsk", "Норильск", "Россия", "Россия", 69.3497, 88.2016),
    _c("ru-petropavlovsk", "Петропавловск-Камчатский", "Россия", "Россия", 53.0244, 158.6435),
    _c("ru-yuzhno", "Южно-Сахалинск", "Россия", "Россия", 46.9591, 142.7380),
    _c("ru-magadan", "Магадан", "Россия", "Россия", 59.5638, 150.8035),
    _c("ru-izhevsk", "Ижевск", "Россия", "Россия", 56.8527, 53.2115),
    _c("ru-krasnodar2", "Красная Поляна", "Россия", "Россия", 43.6833, 40.2000),
    # СНГ
    _c("by-minsk", "Минск", "Беларусь", "СНГ", 53.9006, 27.5590, True),
    _c("by-gomel", "Гомель", "Беларусь", "СНГ", 52.4412, 30.9878),
    _c("by-brest", "Брест", "Беларусь", "СНГ", 52.0976, 23.7341),
    _c("by-vitebsk", "Витебск", "Беларусь", "СНГ", 55.1904, 30.2049),
    _c("ua-kyiv", "Киев", "Украина", "СНГ", 50.4501, 30.5234, True),
    _c("ua-lviv", "Львов", "Украина", "СНГ", 49.8397, 24.0297),
    _c("kz-almaty", "Алматы", "Казахстан", "СНГ", 43.2389, 76.8897, True),
    _c("kz-astana", "Астана", "Казахстан", "СНГ", 51.1605, 71.4704),
    _c("uz-tashkent", "Ташкент", "Узбекистан", "СНГ", 41.2995, 69.2401),
    _c("kg-bishkek", "Бишкек", "Кыргызстан", "СНГ", 42.8746, 74.5698),
    _c("tj-dushanbe", "Душанбе", "Таджикистан", "СНГ", 38.5598, 68.7870),
    _c("am-yerevan", "Ереван", "Армения", "СНГ", 40.1872, 44.5152),
    _c("az-baku", "Баку", "Азербайджан", "СНГ", 40.4093, 49.8671),
    _c("ge-tbilisi", "Тбилиси", "Грузия", "СНГ", 41.7151, 44.8271),
    _c("md-chisinau", "Кишинёв", "Молдова", "СНГ", 47.0105, 28.8638),
    # Мир
    _c("tr-istanbul", "Стамбул", "Турция", "Мир", 41.0082, 28.9784, True),
    _c("tr-antalya", "Анталья", "Турция", "Мир", 36.8969, 30.7133),
    _c("ae-dubai", "Дубай", "ОАЭ", "Мир", 25.2048, 55.2708, True),
    _c("gb-london", "Лондон", "Великобритания", "Мир", 51.5074, -0.1278, True),
    _c("de-berlin", "Берлин", "Германия", "Мир", 52.5200, 13.4050),
    _c("fr-paris", "Париж", "Франция", "Мир", 48.8566, 2.3522, True),
    _c("it-rome", "Рим", "Италия", "Мир", 41.9028, 12.4964),
    _c("es-barcelona", "Барселона", "Испания", "Мир", 41.3874, 2.1686),
    _c("us-newyork", "Нью-Йорк", "США", "Мир", 40.7128, -74.0060, True),
    _c("us-miami", "Майами", "США", "Мир", 25.7617, -80.1918),
    _c("jp-tokyo", "Токио", "Япония", "Мир", 35.6762, 139.6503, True),
    _c("kr-seoul", "Сеул", "Южная Корея", "Мир", 37.5665, 126.9780),
    _c("cn-beijing", "Пекин", "Китай", "Мир", 39.9042, 116.4074),
    _c("cn-shanghai", "Шанхай", "Китай", "Мир", 31.2304, 121.4737),
    _c("th-phuket", "Пхукет", "Таиланд", "Мир", 7.8804, 98.3923, True),
    _c("id-bali", "Бали (Денпасар)", "Индонезия", "Мир", -8.6705, 115.2126),
    _c("eg-cairo", "Каир", "Египет", "Мир", 30.0444, 31.2357),
    _c("il-telaviv", "Тель-Авив", "Израиль", "Мир", 32.0853, 34.7818),
    _c("in-goa", "Гоа", "Индия", "Мир", 15.2993, 74.1240),
    _c("lk-colombo", "Коломбо", "Шри-Ланка", "Мир", 6.9271, 79.8612),
    _c("vn-hanoi", "Ханой", "Вьетнам", "Мир", 21.0278, 105.8342),
    _c("au-sydney", "Сидней", "Австралия", "Мир", -33.8688, 151.2093),
    _c("ca-toronto", "Торонто", "Канада", "Мир", 43.6532, -79.3832),
    _c("fi-helsinki", "Хельсинки", "Финляндия", "Мир", 60.1699, 24.9384),
    _c("pl-warsaw", "Варшава", "Польша", "Мир", 52.2297, 21.0122),
    _c("cz-prague", "Прага", "Чехия", "Мир", 50.0755, 14.4378),
    _c("nl-amsterdam", "Амстердам", "Нидерланды", "Мир", 52.3676, 4.9041),
]

DEFAULT_CITY = dict(CITIES[0])
_BY_ID = {c["id"]: c for c in CITIES}


def find_city(city_id: Optional[str]) -> Optional[dict]:
    if not city_id:
        return None
    c = _BY_ID.get(city_id)
    return dict(c) if c else None


def public_cities() -> list[dict]:
    return [dict(c) for c in CITIES]


def make_city(city_id: Optional[str] = None, name: Optional[str] = None,
              country: Optional[str] = None, lat: Optional[float] = None,
              lon: Optional[float] = None, admin1: Optional[str] = None) -> Optional[dict]:
    """Resolve a built-in city by id or a custom/geocoded city by coordinates."""
    if city_id:
        hit = find_city(city_id)
        if hit:
            return hit
    if name and lat is not None and lon is not None:
        try:
            latf, lonf = float(lat), float(lon)
        except (TypeError, ValueError):
            return None
        if not (-90 <= latf <= 90 and -180 <= lonf <= 180):
            return None
        cid = f"geo:{latf:.4f},{lonf:.4f}"
        return {"id": cid, "name": str(name)[:80], "country": str(country or "")[:60],
                "group": "Найдено", "lat": round(latf, 4), "lon": round(lonf, 4),
                "popular": False, "admin1": str(admin1 or "")[:80]}
    return None


# --------------------------------------------------------------------------- state

def clamp_screen_sec(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return DEFAULT_SCREEN_SEC
    if x <= 0:
        return DEFAULT_SCREEN_SEC
    return round(max(MIN_SCREEN_SEC, min(MAX_SCREEN_SEC, x)), 1)


def _default_state() -> dict:
    return {"city": dict(DEFAULT_CITY), "active": False, "screen_sec": DEFAULT_SCREEN_SEC,
            "last_key": "", "last_attempt": 0, "last_push": 0, "was_connected": False}


def load_state() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:  # noqa: BLE001
        raw = {}
    st = _default_state()
    city = raw.get("city")
    if isinstance(city, dict) and city.get("name") and city.get("lat") is not None and city.get("lon") is not None:
        st["city"] = {
            "id": str(city.get("id") or f"geo:{city['lat']},{city['lon']}"),
            "name": str(city["name"]), "country": str(city.get("country") or ""),
            "group": str(city.get("group") or "Найдено"),
            "lat": round(float(city["lat"]), 4), "lon": round(float(city["lon"]), 4),
            "popular": bool(city.get("popular", False)),
        }
        if city.get("admin1"):
            st["city"]["admin1"] = str(city["admin1"])
    st["active"] = bool(raw.get("active", False))
    st["screen_sec"] = clamp_screen_sec(raw.get("screen_sec"))
    st["last_key"] = str(raw.get("last_key") or "")
    for k in ("last_attempt", "last_push"):
        try:
            st[k] = float(raw.get(k) or 0)
        except (TypeError, ValueError):
            st[k] = 0.0
    st["was_connected"] = bool(raw.get("was_connected", False))
    return st


def save_state(st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- forecast

class WeatherError(RuntimeError):
    pass


_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()
_search_cache: dict[str, tuple[float, list[dict]]] = {}


def _coords_key(city: dict) -> str:
    return f"{float(city['lat']):.3f},{float(city['lon']):.3f}"


def _get_json(url: str, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "kLed/0.5 (+weather mode)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def icon_for_code(code: Optional[int], is_day: int = 1) -> str:
    try:
        c = int(code) if code is not None else 3
    except (TypeError, ValueError):
        c = 3
    if c == 0:
        return "clear" if is_day else "moon"
    if c in (1, 2):
        return "partly" if is_day else "partly_night"
    if c in (45, 48):
        return "fog"
    if c in (51, 53, 55):
        return "drizzle"
    if c in (56, 57, 66, 67):
        return "sleet"
    if c in (61, 63, 65, 80, 81, 82):
        return "rain"
    if c in (71, 73, 75, 77, 85, 86):
        return "snow"
    if c in (95, 96, 99):
        return "storm"
    return "cloudy"


def condition_for_code(code: Optional[int]) -> str:
    try:
        c = int(code) if code is not None else 3
    except (TypeError, ValueError):
        c = 3
    if c == 0:
        return "Ясно"
    if c == 1:
        return "Преимущественно ясно"
    if c == 2:
        return "Переменная облачность"
    if c == 3:
        return "Облачно"
    if c in (45, 48):
        return "Туман"
    if c in (51, 53, 55):
        return "Морось"
    if c in (56, 57, 66, 67):
        return "Мокрый снег"
    if c in (61, 80):
        return "Небольшой дождь"
    if c in (63, 81):
        return "Дождь"
    if c in (65, 82):
        return "Сильный дождь"
    if c in (71, 85):
        return "Небольшой снег"
    if c == 73:
        return "Снег"
    if c in (75, 86):
        return "Сильный снег"
    if c == 77:
        return "Снежная крупа"
    if c == 95:
        return "Гроза"
    if c in (96, 99):
        return "Гроза с градом"
    return "Облачно"


def _fetch_sync(city: dict) -> dict:
    lat, lon = float(city["lat"]), float(city["lon"])
    qs = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}",
        "current": "temperature_2m,weather_code,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
        "timezone": "auto", "forecast_days": 1,
    })
    raw = _get_json("https://api.open-meteo.com/v1/forecast?" + qs)
    cur = raw.get("current") or {}
    daily = raw.get("daily") or {}

    def _first(name: str, default=None):
        vals = daily.get(name)
        if isinstance(vals, list) and vals:
            return vals[0]
        return default

    cur_code = cur.get("weather_code")
    if cur_code is None:
        cur_code = _first("weather_code", 3)
    try:
        cur_code = int(cur_code)
    except (TypeError, ValueError):
        cur_code = 3
    try:
        is_day = int(cur.get("is_day", 1))
    except (TypeError, ValueError):
        is_day = 1
    try:
        daily_code = int(_first("weather_code", cur_code))
    except (TypeError, ValueError):
        daily_code = cur_code

    def _num(v) -> Optional[float]:
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    temp = _num(cur.get("temperature_2m"))
    tmax = _num(_first("temperature_2m_max"))
    tmin = _num(_first("temperature_2m_min"))
    if temp is None and tmax is not None and tmin is not None:
        temp = round((tmax + tmin) / 2.0, 1)
    precip = _num(_first("precipitation_probability_max"))
    wind_kmh = _num(_first("wind_speed_10m_max"))
    date = str(_first("time", "") or "")
    condition = condition_for_code(cur_code if cur.get("weather_code") is not None else daily_code)
    return {
        "fetched_at": time.time(),
        "date": date,
        "timezone": raw.get("timezone") or "",
        "current": {
            "temp": temp, "code": cur_code, "is_day": is_day,
            "icon": icon_for_code(cur_code, is_day),
            "condition": condition,
        },
        "daily": {
            "code": daily_code, "icon": icon_for_code(daily_code, 1),
            "condition": condition_for_code(daily_code),
            "tmax": tmax, "tmin": tmin,
            "precip_prob": None if precip is None else int(round(precip)),
            "wind_ms": None if wind_kmh is None else round(wind_kmh / 3.6, 1),
        },
        "stale": False,
    }


async def get_forecast(city: dict, force: bool = False) -> dict:
    """Cached Open-Meteo forecast for today (30 min TTL); returns stale data on network errors."""
    key = _coords_key(city)
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
    if entry and not force and now - entry["fetched_at"] < CACHE_TTL:
        return entry["data"]
    with _cache_lock:
        entry = _cache.get(key)
        if entry and not force and now - entry.get("last_fail_at", 0) < ERROR_RETRY_S:
            if entry.get("data"):
                d = dict(entry["data"])
                d["stale"] = True
                return d
            raise WeatherError(entry.get("last_error") or "weather fetch failed")
    try:
        data = await asyncio.to_thread(_fetch_sync, city)
    except Exception as e:  # noqa: BLE001
        with _cache_lock:
            ent = _cache.get(key) or {}
            ent["last_fail_at"] = time.time()
            ent["last_error"] = str(e)
            _cache[key] = ent
        if ent.get("data"):
            d = dict(ent["data"])
            d["stale"] = True
            return d
        raise WeatherError(str(e)) from e
    with _cache_lock:
        _cache[key] = {"fetched_at": data["fetched_at"], "data": data, "last_fail_at": 0}
    return data


def forecast_key(fc: dict) -> str:
    cur = fc.get("current") or {}
    day = fc.get("daily") or {}
    return "|".join(str(x) for x in (
        fc.get("date"), cur.get("code"), cur.get("is_day"), cur.get("temp"),
        day.get("code"), day.get("tmax"), day.get("tmin"), day.get("precip_prob"),
    ))


async def search_cities(q: str, lang: str = "en") -> list[dict]:
    """Search any city by name via Open-Meteo geocoding; falls back to the built-in list."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    qk = q.lower()
    lang = "ru" if str(lang or "en").strip().lower() == "ru" else "en"
    with _cache_lock:
        hit = _search_cache.get(qk + "|" + lang)
        if hit and time.time() - hit[0] < 600:
            return [dict(c) for c in hit[1]]
    results: list[dict] = []
    try:
        qs = urllib.parse.urlencode({"name": q, "count": 8, "language": lang, "format": "json"})
        raw = await asyncio.to_thread(_get_json, "https://geocoding-api.open-meteo.com/v1/search?" + qs, 8.0)
        for r in raw.get("results") or []:
            try:
                lat, lon = float(r["latitude"]), float(r["longitude"])
            except (KeyError, TypeError, ValueError):
                continue
            name = str(r.get("name") or "").strip()
            if not name:
                continue
            country = str(r.get("country") or r.get("country_code") or "").strip()
            admin1 = str(r.get("admin1") or "").strip()
            cid = f"geo:{lat:.4f},{lon:.4f}"
            results.append({"id": cid, "name": name, "country": country, "admin1": admin1,
                            "group": "Найдено", "lat": round(lat, 4), "lon": round(lon, 4),
                            "popular": False})
    except Exception:  # noqa: BLE001
        results = []
    if not results:
        results = [dict(c) for c in CITIES if qk in c["name"].lower()][:8]
        for c in results:
            c["group"] = "Найдено"
    with _cache_lock:
        _search_cache[qk + "|" + lang] = (time.time(), results)
    return [dict(c) for c in results]


# --------------------------------------------------------------------------- rendering

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
SUN_Y = (255, 214, 10)
SUN_O = (255, 176, 32)
SUN_P = (255, 240, 150)
CLOUD_L = (214, 224, 240)
CLOUD_M = (166, 182, 206)
CLOUD_D = (102, 120, 150)
CLOUD_B = (120, 138, 166)
RAIN = (76, 201, 255)
RAIN_D = (34, 126, 190)
SNOW = (240, 247, 255)
SNOW_B = (168, 208, 255)
FOG = (164, 174, 190)
FOG_D = (112, 122, 140)
MOON = (214, 220, 255)
BOLT = (255, 228, 96)
CLOUD_STORM = (98, 112, 136)
RANGE_HI = (255, 196, 77)
RANGE_LO = (127, 208, 255)
RANGE_SEP = (138, 147, 166)

# Fixed 32-colour palette (power of two, all GIF colours come from here).
PALETTE_COLS = [
    BLACK, WHITE,
    SUN_Y, SUN_O, SUN_P, BOLT,
    CLOUD_L, CLOUD_M, CLOUD_D, CLOUD_B,
    RAIN, RAIN_D, SNOW, SNOW_B,
    FOG, FOG_D, MOON,
    CLOUD_STORM, (74, 88, 110), (52, 64, 84),
    RANGE_HI, RANGE_LO, RANGE_SEP,
    (255, 255, 255),
    (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0),
]
assert len(PALETTE_COLS) == 32
PALETTE = bytes(v for c in PALETTE_COLS for v in c)

_CLOUD_ROWS = [
    "...LLLLLL.....",
    "..LLLLLLLLL...",
    ".LLLLLLLLLLL..",
    "LLLLLLLLLLLLL.",
    "MMMMMMMMMMMMM.",
    ".MMMMMMMMMMM..",
    "..DDDDDDDDD...",
]
_FRONT_CLOUD_ROWS = [
    "...LLLLLL...",
    "..LLLLLLLL..",
    ".LLLLLLLLLL.",
    "LLLLLLLLLLLL",
    "MMMMMMMMMMMM",
    ".MMMMMMMMMM.",
    "..DDDDDDDD..",
]
_BACK_CLOUD_ROWS = [
    "...LLLLLL...",
    "..LLLLLLLL..",
    ".LLLLLLLLLL.",
    "LLLLLLLLLLLL",
    "MMMMMMMMMMMM",
    ".MMMMMMMMMMM",
    "..DDDDDDDDDD",
]
_SMALL_MOON_ROWS = [
    "...MMM..",
    "..MMM...",
    ".MMM....",
    ".MMM....",
    ".MMM....",
    "..MMM...",
    "...MMMM.",
]
_CMAP_CLOUD = {"L": CLOUD_L, "M": CLOUD_M, "D": CLOUD_D}
_CMAP_STORM = {"L": CLOUD_STORM, "M": (74, 88, 110), "D": (52, 64, 84)}
_BOLT_SHAPES = [
    ["..YY.", ".YY..", "YYYY.", "..YY.", ".YY..", "YY..."],
    [".YY..", "YY...", "YYYY.", ".YY..", "YY...", "Y...."],
]

_font_temp: ImageFont.FreeTypeFont | None = None
_font_range: ImageFont.FreeTypeFont | None = None


def _ftemp() -> ImageFont.FreeTypeFont:
    global _font_temp
    if _font_temp is None:
        _font_temp = ImageFont.truetype(str(FONT_TEMP_PATH), 14)
    return _font_temp


def _frange() -> ImageFont.FreeTypeFont:
    global _font_range
    if _font_range is None:
        _font_range = ImageFont.truetype(str(FONT_RANGE_PATH), 12)
    return _font_range


def _spx(px, x: int, y: int, col) -> None:
    if 0 <= x < W and 0 <= y < H:
        px[x, y] = col


def _sprite(px, ox: int, oy: int, rows, cmap) -> None:
    for j, row in enumerate(rows):
        for i, ch in enumerate(row):
            if ch in cmap:
                _spx(px, ox + i, oy + j, cmap[ch])


def _sprite_outlined(px, ox: int, oy: int, rows, cmap, outline=BLACK) -> None:
    """Draw a foreground sprite with a 1 px 8-connected outline so layered shapes
    (two clouds, sun/moon behind cloud, bolt over storm cloud) never merge on LEDs."""
    offs = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1))
    for j, row in enumerate(rows):
        for i, ch in enumerate(row):
            if ch in cmap:
                for dx, dy in offs:
                    x, y = ox + i + dx, oy + j + dy
                    if 0 <= x < 16 and 0 <= y < 16:
                        px[x, y] = outline
    for j, row in enumerate(rows):
        for i, ch in enumerate(row):
            if ch in cmap:
                x, y = ox + i, oy + j
                if 0 <= x < 16 and 0 <= y < 16:
                    px[x, y] = cmap[ch]


def _circle(px, cx: float, cy: float, r: float, col, cond=None) -> None:
    for y in range(16):
        for x in range(16):
            dx, dy = x - cx, y - cy
            if dx * dx + dy * dy <= r * r + 0.3 and (cond is None or cond(dx, dy)):
                _spx(px, x, y, col)


def _sun(px, cx: float, cy: float, r: float, phase: int, rays: bool = True, ray_len: int = 2) -> None:
    _circle(px, cx, cy, r, SUN_Y)
    _circle(px, cx, cy, max(0.0, r - 1.2), SUN_P, cond=lambda dx, dy: dx <= 0 and dy <= 0)
    if not rays:
        return
    dirs = [(0, -1), (0, 1), (-1, 0), (1, 0), (-1, -1), (1, -1), (-1, 1), (1, 1)]
    d0 = r + 1.6
    for i, (dx, dy) in enumerate(dirs):
        col = SUN_Y if (phase + i) % 3 else SUN_O
        x1 = int(round(cx + dx * d0)); y1 = int(round(cy + dy * d0))
        _spx(px, x1, y1, col)
        if ray_len >= 2 and (phase + i) % 2 == 0:
            _spx(px, int(round(cx + dx * (d0 + 1))), int(round(cy + dy * (d0 + 1))), col)


def _flake(px, x: int, y: int, big: bool = True) -> None:
    _spx(px, x, y, SNOW)
    if big:
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            _spx(px, x + dx, y + dy, SNOW_B)


def weather_icon(kind: str, t: int) -> Image.Image:
    """16x16 animated icon for a weather kind at phase t (0..15)."""
    icon = Image.new("RGB", (16, 16), BLACK)
    px = icon.load()
    if kind == "clear":
        _sun(px, 8, 8, 4, t, rays=True, ray_len=2)
        if t % 2 == 0:
            for x, y in ((8, 1), (15, 8), (1, 8)):
                _spx(px, x, y, SUN_O)
    elif kind == "moon":
        _circle(px, 8, 8, 5, MOON)
        _circle(px, 10, 7, 4, BLACK)
        _spx(px, 5, 4, MOON); _spx(px, 4, 10, MOON)
        if t % 4 == 0:
            _spx(px, 12, 3, WHITE); _spx(px, 11, 3, MOON)
        elif t % 4 == 2:
            _spx(px, 3, 6, WHITE)
    elif kind == "partly":
        _sun(px, 5.0, 5.0, 2.8, t, rays=True, ray_len=1)
        _sprite_outlined(px, 3, 6, _FRONT_CLOUD_ROWS, _CMAP_CLOUD)
    elif kind == "partly_night":
        _sprite(px, 0, 1, _SMALL_MOON_ROWS, {"M": MOON})
        if t % 3 == 0:
            _spx(px, 12, 2, WHITE)
        elif t % 3 == 1:
            _spx(px, 14, 3, MOON)
        _sprite_outlined(px, 3, 6, _FRONT_CLOUD_ROWS, _CMAP_CLOUD)
    elif kind == "cloudy" or kind == "unknown":
        back = {"L": CLOUD_M, "M": CLOUD_B, "D": CLOUD_D}
        dx = -1 if t % 6 < 3 else 0
        _sprite(px, 4 + dx, 2, _BACK_CLOUD_ROWS, back)
        _sprite_outlined(px, 0, 6, _FRONT_CLOUD_ROWS, _CMAP_CLOUD)
    elif kind == "fog":
        rows = [(2, 12, 2), (4, 14, 6), (1, 11, 9), (3, 13, 12)]
        for i, (x0, x1, y) in enumerate(rows):
            xx0 = x0 + ((t + i) % 3) - 1
            for x in range(xx0, min(16, x1 + ((t + i) % 3) - 1)):
                if 0 <= x < 16:
                    _spx(px, x, y, FOG if i % 2 == 0 else FOG_D)
                    if i in (0, 2):
                        _spx(px, x, y + 1, FOG_D)
    else:
        storm = kind == "storm"
        _sprite(px, 0, 0, _CLOUD_ROWS, _CMAP_STORM if storm else _CMAP_CLOUD)
        if kind in ("rain", "storm", "drizzle", "sleet"):
            # Drops are born dim under the cloud, move strictly downward, fade out at the
            # bottom and only then reappear — so there is no visible upward jump on wrap.
            # Row y=7 stays black so precipitation never merges into the bottom of the cloud.
            if kind == "rain":
                drops = ((4, 0), (9, 5), (12, 10))
                for dx, off in drops:
                    u = (t + off) % ICON_PHASES
                    if u > 11:
                        continue
                    y = 8 + int(round(7 * u / 11.0))
                    if 2 <= u <= 9:
                        _spx(px, dx, y, RAIN)
                        if y - 1 >= 8:
                            _spx(px, dx, y - 1, RAIN_D)
                        if y - 2 >= 8:
                            _spx(px, dx, y - 2, RAIN_D)
                    else:
                        _spx(px, dx, y, RAIN_D)
            elif kind == "drizzle":
                for dx, off in ((5, 0), (9, 4), (12, 8), (7, 11)):
                    u = (t + off) % ICON_PHASES
                    if u > 9:
                        continue
                    y = 9 + int(round(6 * u / 9.0))
                    _spx(px, dx, y, RAIN if 2 <= u <= 7 else RAIN_D)
            elif kind == "storm":
                for dx, off in ((2, 0), (13, 6)):
                    u = (t + off) % ICON_PHASES
                    if u > 10:
                        continue
                    y = 8 + int(round(7 * u / 10.0))
                    if 2 <= u <= 8:
                        _spx(px, dx, y, RAIN)
                        if y - 1 >= 8:
                            _spx(px, dx, y - 1, RAIN_D)
                    else:
                        _spx(px, dx, y, RAIN_D)
                bolt = _BOLT_SHAPES[(t // 2) % 2]
                bcol = BOLT if t % 8 not in (0, 1) else WHITE
                _sprite_outlined(px, 5, 5, bolt, {"Y": bcol})
            elif kind == "sleet":
                # One snowflake and two drops, both fading at the loop ends.
                u = t % ICON_PHASES
                if u <= 11:
                    ys = 8 + int(round(7 * u / 11.0))
                    _flake(px, 4, ys, big=(2 <= u <= 9))
                for dx, off in ((9, 4), (12, 9)):
                    ud = (t + off) % ICON_PHASES
                    if ud > 11:
                        continue
                    yd = 8 + int(round(7 * ud / 11.0))
                    if 2 <= ud <= 9:
                        _spx(px, dx, yd, RAIN)
                        if yd - 1 >= 8:
                            _spx(px, dx, yd - 1, RAIN_D)
                    else:
                        _spx(px, dx, yd, RAIN_D)
        elif kind == "snow":
            # Snowflakes also fade in at the top / out at the bottom; motion is strictly downward.
            for dx, off, center in ((3, 0, True), (9, 5, False), (12, 10, True)):
                u = (t + off) % ICON_PHASES
                if u > 11:
                    continue
                y = 8 + int(round(7 * u / 11.0))
                if 2 <= u <= 9:
                    _flake(px, dx, y, big=center)
                    if not center:
                        _spx(px, dx, y, SNOW)
                else:
                    _spx(px, dx, y, SNOW_B)
    return icon


def fmt_temp(v: Optional[float]) -> str:
    if v is None:
        return "--°"
    r = int(round(float(v)))
    if r > 0:
        return f"+{r}°"
    if r < 0:
        return f"−{abs(r)}°"
    return "0°"


WEATHER_TEMP_SIZE = 14
WEATHER_RANGE_SIZE = 12


def _crop_1bit_glyphs(text: str, strike: int) -> tuple[list[tuple[list[list[int]], int]], int, int]:
    """Rasterize ``text`` in TerminusPixel16-Bold at the compact weather strike (12/14 px).

    Weather is the one deliberate exception to the global fixed 16 px system strike:
    it keeps the v0.17.3 compact font sizes and never scrolls. The font file is still
    the canonical TerminusPixel16-Bold.ttf.
    """
    eff_size = int(strike)
    font_file = str(FONT_RANGE_PATH if eff_size <= WEATHER_RANGE_SIZE else FONT_TEMP_PATH)
    if not Path(font_file).is_file():
        font_file = kfonts.resolve_font(kfonts.DEFAULT_FONT) or font_file
    items: list[tuple[list[list[int]], int]] = []
    tops: list[int] = []
    bots: list[int] = []
    for ch in text:
        crows, ctop = kfonts._char_1bit(font_file, eff_size, ch)
        if not crows:
            items.append(([[0] * 3], 0))
            continue
        items.append((crows, ctop))
        tops.append(ctop)
        bots.append(ctop + len(crows))
    return items, (min(tops) if tops else 0), (max(bots) if bots else 1)


def _render_frame(icon: str, t: int, temp_text: Optional[str] = None,
                  range_segs: Optional[list[tuple[str, tuple[int, int, int]]]] = None) -> Image.Image:
    img = Image.new("RGB", (W, H), BLACK)
    img.paste(weather_icon(icon, t), (0, 0))
    px = img.load()
    if range_segs is not None:
        # Center cap/digit baseline ("0", size 12) strictly at y = 4..11
        # (4 px top, 4 px bottom; degree sign sits at y = 3..6) and x inside safe box 18..62.
        _, d_top, d_bot = _crop_1bit_glyphs("0", 12)
        origin_y = (H - (d_bot - d_top)) // 2 - d_top
        seg_glyphs = [(_crop_1bit_glyphs(seg, 12)[0], col) for seg, col in range_segs]
        flat_count = sum(len(gs) for gs, _ in seg_glyphs)
        tw = sum(len(g[0]) for gs, _ in seg_glyphs for g, _ in gs) + max(0, flat_count - 1)
        x = 18 + max(0, (45 - tw) // 2)
        for gs, col in seg_glyphs:
            for rows, ctop in gs:
                gw = len(rows[0])
                for ry, row in enumerate(rows):
                    dy = origin_y + ctop + ry
                    if 0 <= dy < H:
                        for rx, bit in enumerate(row):
                            if bit and 17 <= x + rx < W - 1:
                                px[x + rx, dy] = col
                x += gw + 1
    else:
        # Center cap/digit baseline ("0", size 14) strictly at y = 3..12
        # (3 px top, 3 px bottom; degree sign sits at y = 2..5) and x inside safe box 18..62.
        text = temp_text or "--°"
        _, d_top, d_bot = _crop_1bit_glyphs("0", 14)
        origin_y = (H - (d_bot - d_top)) // 2 - d_top
        glyphs, _, _ = _crop_1bit_glyphs(text, 14)
        tw = sum(len(g[0]) for g, _ in glyphs) + max(0, len(glyphs) - 1)
        x = 18 + max(0, (45 - tw) // 2)
        for rows, ctop in glyphs:
            gw = len(rows[0])
            for ry, row in enumerate(rows):
                dy = origin_y + ctop + ry
                if 0 <= dy < H:
                    for rx, bit in enumerate(row):
                        if bit and 17 <= x + rx < W - 1:
                            px[x + rx, dy] = WHITE
            x += gw + 1
    return img


def _range_segs(tmax: Optional[float], tmin: Optional[float]) -> list[tuple[str, tuple[int, int, int]]]:
    if tmax is None and tmin is None:
        return [("--°/--°", RANGE_SEP)]
    hi = fmt_temp(tmax) if tmax is not None else "--°"
    lo = fmt_temp(tmin) if tmin is not None else "--°"

    def _width(segs_list: list[tuple[str, tuple[int, int, int]]]) -> int:
        gs, _, _ = _crop_1bit_glyphs("".join(s for s, _ in segs_list), 12)
        return sum(len(g[0]) for g, _ in gs) + max(0, len(gs) - 1)

    cand = [(hi, RANGE_HI), ("/", RANGE_SEP), (lo, RANGE_LO)]
    if _width(cand) > 44:
        # Extreme two-digit ranges drop degree signs so text keeps clean margins on both sides.
        cand = [(hi.rstrip("°"), RANGE_HI), ("/", RANGE_SEP), (lo.rstrip("°"), RANGE_LO)]
    return cand


_media_cache: dict[tuple, dict] = {}
_media_lock = threading.Lock()


def build_media(fc: Optional[dict], screen_sec: Optional[float] = None) -> dict:
    """Build the alternating GIF + preview sprite for a forecast (cached by forecast + screen interval)."""
    cur = (fc or {}).get("current") or {}
    day = (fc or {}).get("daily") or {}
    # Both Screen A (current temp) and Screen B (today's max/min) show the exact same
    # current weather icon pixel-for-pixel with continuous animation phase.
    icon = cur.get("icon") or day.get("icon") or "unknown"
    temp_text = fmt_temp(cur.get("temp"))
    segs = _range_segs(day.get("tmax"), day.get("tmin"))
    sec = clamp_screen_sec(screen_sec)
    per_screen = max(4, int(round(sec * 1000.0 / FRAME_MS)))
    key = (icon, temp_text, tuple(segs), per_screen)
    with _media_lock:
        hit = _media_cache.get(key)
        if hit is not None:
            return hit
    frames: list[Image.Image] = []
    for i in range(per_screen):
        frames.append(_render_frame(icon, i % ICON_PHASES, temp_text=temp_text))
    for i in range(per_screen):
        frames.append(_render_frame(icon, (per_screen + i) % ICON_PHASES, range_segs=segs))
    delay_cs = max(2, int(round(FRAME_MS / 10.0)))
    gif = scene_presets._encode_gif_raw(frames, delay_cs, PALETTE, use_delta=False)
    sprite = Image.new("RGB", (W * len(frames), H), BLACK)
    for i, fr in enumerate(frames):
        sprite.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sprite.save(buf, "PNG")
    screen_s = per_screen * FRAME_MS / 1000.0
    media = {"gif": gif, "sprite": buf.getvalue(), "frames": len(frames),
             "interval_ms": FRAME_MS, "frame_ms": FRAME_MS, "duration_s": screen_s * 2,
             "screen_s": screen_s, "screen_sec": sec,
             "temp": temp_text, "range": [s for s, _ in segs]}
    with _media_lock:
        if len(_media_cache) > 24:
            _media_cache.pop(next(iter(_media_cache)))
        _media_cache[key] = media
    return media

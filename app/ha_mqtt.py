"""Home Assistant MQTT Auto-Discovery client, pop-up notifications & Home Sensors mode.

Implements a zero-dependency pure-asyncio MQTT 3.1.1 client (TCP & TLS, username/password,
Last Will & Testament, retained Discovery configs, QoS 0/1, automatic reconnect) so kLed
runs out-of-the-box inside any Docker/venv environment without extra C extensions.
"""
from __future__ import annotations

import asyncio
import io
import json
import math
import os
import ssl
import struct
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from PIL import Image, ImageDraw

from . import fonts as kfonts, presets as scene_presets

W, H = 64, 16
BLACK = (0, 0, 0)
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
MQTT_FILE = DATA_DIR / "mqtt.json"
SENSORS_FILE = DATA_DIR / "sensors.json"

NOTIFY_ICONS = ["check", "bell", "warn", "info", "home", "print", "bolt", "heart", "none"]
SENSOR_ICONS = ["home", "temp", "drop", "co2", "bolt", "out"]

HA_MODES = [
    "clock",
    "weather",
    "astro",
    "eco",
    "sensors",
    "events",
    "finance",
    "playlist",
    "preset_free",
    "preset_busy",
    "preset_call",
]

MQTT_DEFAULT: dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": 1883,
    "tls": False,
    "username": "",
    "password": "",
    "topic_prefix": "kled",
    "discovery_prefix": "homeassistant",
    "device_name": "kLed Panel",
    "api_token": "",
}

SENSORS_DEFAULT: dict[str, Any] = {
    "active": False,
    "rotate_s": 6,
    "started_at": 0.0,
    "last_key": "",
    "last_attempt": 0.0,
    "last_push": 0.0,
    "cards": [
        {
            "id": "s1",
            "enabled": True,
            "name": "Комната",
            "icon": "home",
            "line1_topic": "homeassistant/sensor/room_temp/state",
            "line1_json_key": "",
            "line1_suffix": "°C",
            "line1_color": "ffd666",
            "line1_value": "+23.4°C",
            "line2_topic": "homeassistant/sensor/room_co2/state",
            "line2_json_key": "",
            "line2_suffix": "",
            "line2_color": "37eb91",
            "line2_value": "CO2 610",
        },
        {
            "id": "s2",
            "enabled": False,
            "name": "Улица",
            "icon": "out",
            "line1_topic": "",
            "line1_json_key": "",
            "line1_suffix": "°C",
            "line1_color": "7fd0ff",
            "line1_value": "-2.5°C",
            "line2_topic": "",
            "line2_json_key": "",
            "line2_suffix": "%",
            "line2_color": "b8c7e0",
            "line2_value": "78%",
        },
    ],
}


def _rgb(hex_s: str, fallback: tuple[int, int, int] = (55, 235, 145)) -> tuple[int, int, int]:
    s = str(hex_s or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return fallback


def load_mqtt_config() -> dict[str, Any]:
    try:
        raw = json.loads(MQTT_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:  # noqa: BLE001
        raw = {}
    out = dict(MQTT_DEFAULT)
    out["enabled"] = bool(raw.get("enabled", False))
    out["host"] = str(raw.get("host") or "").strip()[:120]
    try:
        out["port"] = max(1, min(65535, int(raw.get("port") or 1883)))
    except (TypeError, ValueError):
        out["port"] = 1883
    out["tls"] = bool(raw.get("tls", False))
    out["username"] = str(raw.get("username") or "").strip()[:120]
    out["password"] = str(raw.get("password") or "")[:200]
    tp = str(raw.get("topic_prefix") or "kled").strip().strip("/")[:60]
    dp = str(raw.get("discovery_prefix") or "homeassistant").strip().strip("/")[:60]
    out["topic_prefix"] = tp or "kled"
    out["discovery_prefix"] = dp or "homeassistant"
    out["device_name"] = str(raw.get("device_name") or "kLed Panel").strip()[:60] or "kLed Panel"
    out["api_token"] = str(raw.get("api_token") or "").strip()[:120]
    return out


def save_mqtt_config(cfg: dict[str, Any]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        MQTT_FILE.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def public_mqtt_config(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    c = dict(cfg or load_mqtt_config())
    has_pw = bool(c.get("password"))
    c["password"] = "••••••••" if has_pw else ""
    c["has_password"] = has_pw
    has_tok = bool(c.get("api_token"))
    c["api_token"] = "••••••••" if has_tok else ""
    c["has_api_token"] = has_tok
    return c


def load_sensors() -> dict[str, Any]:
    try:
        raw = json.loads(SENSORS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:  # noqa: BLE001
        raw = {}
    out: dict[str, Any] = {
        "active": bool(raw.get("active", False)),
        "rotate_s": max(3, min(60, int(raw.get("rotate_s") or 6))),
        "started_at": float(raw.get("started_at") or 0.0),
        "last_key": str(raw.get("last_key") or ""),
        "last_attempt": float(raw.get("last_attempt") or 0.0),
        "last_push": float(raw.get("last_push") or 0.0),
    }
    # Only use demo defaults when the file has no "cards" field at all (first run / old config).
    # An explicitly saved empty list must stay empty — deleting all sensor cards must persist.
    raw_cards = raw.get("cards") if isinstance(raw.get("cards"), list) else SENSORS_DEFAULT["cards"]
    cards = []
    for idx, c in enumerate(raw_cards[:4]):
        if not isinstance(c, dict):
            continue
        ic = str(c.get("icon") or "home")
        if ic not in SENSOR_ICONS:
            ic = "home"
        cards.append({
            "id": str(c.get("id") or f"s{idx + 1}")[:24],
            "enabled": bool(c.get("enabled", idx == 0)),
            "name": str(c.get("name") or f"Датчик {idx + 1}").strip()[:32],
            "icon": ic,
            "line1_topic": str(c.get("line1_topic") or "").strip()[:160],
            "line1_json_key": str(c.get("line1_json_key") or "").strip()[:80],
            "line1_suffix": str(c.get("line1_suffix") or "")[:12],
            "line1_color": str(c.get("line1_color") or "ffd666").lstrip("#")[:6],
            "line1_value": str(c.get("line1_value") or "—")[:16],
            "line2_topic": str(c.get("line2_topic") or "").strip()[:160],
            "line2_json_key": str(c.get("line2_json_key") or "").strip()[:80],
            "line2_suffix": str(c.get("line2_suffix") or "")[:12],
            "line2_color": str(c.get("line2_color") or "37eb91").lstrip("#")[:6],
            "line2_value": str(c.get("line2_value") or "")[:16],
        })
    out["cards"] = cards
    return out


def save_sensors(st: dict[str, Any]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SENSORS_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def extract_sensor_text(payload_str: str, json_key: str, suffix: str) -> str:
    raw = (payload_str or "").strip()
    if not raw:
        return "—"
    val: Any = raw
    if json_key or (raw.startswith("{") and raw.endswith("}")):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                if json_key:
                    cur: Any = obj
                    for part in json_key.split("."):
                        cur = cur.get(part) if isinstance(cur, dict) else None
                    if cur is not None:
                        val = cur
                else:
                    for cand in ("value", "state", "temperature", "humidity", "co2", "power"):
                        if cand in obj:
                            val = obj[cand]
                            break
        except Exception:  # noqa: BLE001
            pass
    s = str(val).strip()
    try:
        f = float(s)
        if abs(f) >= 100 or abs(f - round(f)) < 0.05:
            s = str(int(round(f)))
        else:
            s = f"{f:.1f}"
        if suffix.strip().startswith("°") and f > 0 and not s.startswith("+"):
            s = "+" + s
    except ValueError:
        pass
    if suffix and not s.endswith(suffix):
        s = s + suffix
    return s[:12]


# --------------------------------------------------------------------------- 64x16 pixel icons & renderers

def _draw_sensor_icon(im: Image.Image, kind: str) -> None:
    px = im.load()
    if kind == "temp":
        # Crisp thermometer inside x=5..11, y=2..13
        for y in range(2, 10):
            px[7, y] = (170, 185, 210)
            px[9, y] = (170, 185, 210)
        px[8, 2] = (170, 185, 210)
        for y in range(5, 10):
            px[8, y] = (255, 95, 75)
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                if dx * dx + dy * dy <= 5:
                    px[8 + dx, 11 + dy] = (255, 90, 70)
    elif kind == "drop":
        rows = (
            "....BB....",
            "...BBBB...",
            "..BBLLBB..",
            ".BBLLLLBB.",
            ".BBBBBBBB.",
            "BBBBBBBBBB",
            "BBBBBBBBBB",
            ".BBBBBBBB.",
            "..BBBBBB..",
        )
        for ry, r in enumerate(rows):
            for rx, ch in enumerate(r):
                if ch == "B":
                    px[3 + rx, 3 + ry] = (62, 175, 255)
                elif ch == "L":
                    px[3 + rx, 3 + ry] = (185, 232, 255)
    elif kind == "co2":
        # Fresh air cloud badge inside x=2..14, y=4..12
        rows = (
            "...GGGGGG...",
            "..GGGGGGGG..",
            ".GGGLLLLGGG.",
            "GGGGGGGGGGGG",
            "GGGGGGGGGGGG",
            ".GGGGGGGGGG.",
        )
        for ry, r in enumerate(rows):
            for rx, ch in enumerate(r):
                if ch == "G":
                    px[2 + rx, 5 + ry] = (48, 215, 132)
                elif ch == "L":
                    px[2 + rx, 5 + ry] = (175, 255, 205)
    elif kind == "bolt":
        bolt = (
            "....YYY.",
            "...YYY..",
            "..YYY...",
            ".YYYYYYY",
            "...YYY..",
            "..YYY...",
            ".YYY....",
            "YY......",
        )
        for ry, r in enumerate(bolt):
            for rx, ch in enumerate(r):
                if ch == "Y":
                    px[4 + rx, 4 + ry] = (255, 218, 68)
    elif kind == "out":
        # Pine tree + ground inside x=3..13, y=2..13
        tree = (
            "....GG....",
            "...GGGG...",
            "..GGGGGG..",
            "...GGGG...",
            "..GGGGGG..",
            ".GGGGGGGG.",
            "..GGGGGG..",
            ".GGGGGGGG.",
            "GGGGGGGGGG",
            "....TT....",
            "....TT....",
        )
        for ry, r in enumerate(tree):
            for rx, ch in enumerate(r):
                if ch == "G":
                    px[3 + rx, 2 + ry] = (54, 210, 125)
                elif ch == "T":
                    px[3 + rx, 2 + ry] = (170, 115, 65)
    else:  # "home"
        house = (
            ".....RR.....",
            "....RRRR....",
            "...RRRRRR...",
            "..RRRRRRRR..",
            ".RRRRRRRRRR.",
            "..WWWWWWWW..",
            "..WWYYYYWW..",
            "..WWYYYYWW..",
            "..WWWWWWWW..",
            "..WWWWWWWW..",
        )
        for ry, r in enumerate(house):
            for rx, ch in enumerate(r):
                if ch == "R":
                    px[2 + rx, 3 + ry] = (255, 130, 65)
                elif ch == "W":
                    px[2 + rx, 3 + ry] = (215, 224, 240)
                elif ch == "Y":
                    px[2 + rx, 3 + ry] = (255, 214, 90)


def _sensor_chars(card: dict):
    c1 = _rgb(str(card.get("line1_color") or "ffd666"), (255, 214, 102))
    c2 = _rgb(str(card.get("line2_color") or "37eb91"), (55, 235, 145))
    v1 = str(card.get("line1_value") or "—").strip()
    v2 = str(card.get("line2_value") or "").strip()
    chars: list[tuple[str, tuple[int, int, int]]] = [(ch, c1) for ch in v1]
    if v2:
        chars.append((" ", c2))
        chars.extend((ch, c2) for ch in v2)
    return chars


SENSOR_TEXT_X0 = 19
SENSOR_TEXT_W = W - 1 - SENSOR_TEXT_X0  # x = 19..62 inside the safe frame
SENSOR_SIZES = (16, 14, 12, 10, 8)
SENSOR_TWO_LINE_SIZES = (10, 8)


def _sensor_strip_sized(chars, size: int, panel_h: int = H) -> Image.Image:
    text = "".join(ch for ch, _ in chars)
    glyphs = kfonts.rasterize_compact_glyph_rows(text, size=size, font_key="pixel", panel_h=panel_h)
    widths = [len(g[0]) if g else 0 for g in glyphs]
    total = sum(widths) + max(0, len(chars) - 1)
    strip = Image.new("RGB", (max(1, total), panel_h), BLACK)
    px = strip.load()
    x0 = 0
    for g, col, gw in zip(glyphs, (c for _, c in chars), widths):
        for y, row in enumerate(g):
            if 0 <= y < panel_h:
                for x, bit in enumerate(row):
                    if bit:
                        px[x0 + x, y] = col
        x0 += gw + 1
    return strip


def _sensor_strip(card: dict) -> Image.Image:
    rows = _sensor_layout(card)
    return rows[0][0]


def _sensor_tokens(chars):
    tokens: list[list[tuple[str, tuple[int, int, int]]]] = []
    cur: list[tuple[str, tuple[int, int, int]]] = []
    for ch, col in chars:
        if ch == " ":
            if cur:
                tokens.append(cur)
                cur = []
        else:
            cur.append((ch, col))
    if cur:
        tokens.append(cur)
    return tokens


def _sensor_wrap_tokens(tokens, size: int, max_rows: int = 2):
    rows: list[list[tuple[str, tuple[int, int, int]]]] = []
    cur: list[tuple[str, tuple[int, int, int]]] = []
    for tok in tokens:
        if _sensor_strip_sized(tok, size, panel_h=8).width > SENSOR_TEXT_W:
            return None
        cand = cur + ([(" ", (255, 255, 255))] if cur else []) + tok
        if cur and _sensor_strip_sized(cand, size, panel_h=8).width > SENSOR_TEXT_W:
            rows.append(cur)
            cur = list(tok)
            if len(rows) >= max_rows:
                return None
        else:
            cur = cand
    if cur:
        rows.append(cur)
    return rows if len(rows) <= max_rows else None


def _sensor_layout(card: dict) -> list[tuple[Image.Image, int]]:
    """Static sensor layout: single line if it fits, otherwise two readable wrap rows."""
    chars = _sensor_chars(card)
    for size in SENSOR_SIZES:
        strip = _sensor_strip_sized(chars, size, panel_h=H)
        if strip.width <= SENSOR_TEXT_W:
            return [(strip, H)]
    tokens = _sensor_tokens(chars)
    for size in SENSOR_TWO_LINE_SIZES:
        rows = _sensor_wrap_tokens(tokens, size, max_rows=2)
        if rows:
            return [(_sensor_strip_sized(r, size, panel_h=8), 8) for r in rows]
    # Extreme values: keep all chars visible without scrolling by wrapping at 8 px.
    tokens = []
    for tok in _sensor_tokens(chars):
        chunk: list[tuple[str, tuple[int, int, int]]] = []
        for item in tok:
            cand = chunk + [item]
            if chunk and _sensor_strip_sized(cand, 8, panel_h=8).width > SENSOR_TEXT_W:
                tokens.append(chunk)
                chunk = [item]
            else:
                chunk = cand
        if chunk:
            tokens.append(chunk)
    rows = _sensor_wrap_tokens(tokens, 8, max_rows=2)
    if not rows:
        rows = [tokens[0]] if tokens else []
    return [(_sensor_strip_sized(r, 8, panel_h=8), 8) for r in rows]


def render_sensor_card_frame(card: dict[str, Any], scroll_offset: int = 0) -> Image.Image:
    """Render one 64x16 Home Sensor card statically (compact canonical face, no scroll)."""
    im = Image.new("RGB", (W, H), BLACK)
    _draw_sensor_icon(im, str(card.get("icon") or "home"))
    rows = _sensor_layout(card)
    for idx, (strip, row_h) in enumerate(rows):
        x = SENSOR_TEXT_X0 + max(0, (SENSOR_TEXT_W - strip.width) // 2)
        y = 0 if len(rows) == 1 else idx * 8
        im.paste(strip, (x, y))
    return im


def build_sensor_media(card: dict[str, Any]) -> dict[str, Any]:
    """Static single-frame Home Sensor media (values fit statically, never scroll)."""
    frames = [render_sensor_card_frame(card)]
    return {
        "gif": scene_presets._encode_gif_raw(frames, 2, scene_presets.make_palette(frames, 16), use_delta=False),
        "sprite": _sprite_png_sensor(frames),
        "frames": 1,
        "interval_ms": 0,
        "scrolls": False,
    }


def _sprite_png_sensor(frames: list[Image.Image]) -> bytes:
    sp = Image.new("RGB", (W * len(frames), H), BLACK)
    for i, fr in enumerate(frames):
        sp.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sp.save(buf, "PNG")
    return buf.getvalue()

def _draw_notify_icon(im: Image.Image, kind: str, accent: tuple[int, int, int], pulse: float = 1.0) -> int:
    """Draw 12x12 left notification badge and return text start x."""
    if kind == "none":
        return 1
    px = im.load()
    ac = tuple(max(0, min(255, int(v * pulse))) for v in accent)
    dim = tuple(max(0, min(255, int(v * 0.32 * pulse))) for v in accent)
    cx, cy = 7, 8
    if kind in ("check", "warn", "info"):
        for dy in range(-5, 6):
            for dx in range(-5, 6):
                d2 = dx * dx + dy * dy
                if d2 <= 20:
                    px[cx + dx, cy + dy] = dim
                elif d2 <= 29:
                    px[cx + dx, cy + dy] = ac
        if kind == "check":
            for gx, gy in ((4, 8), (5, 9), (6, 10), (7, 9), (8, 8), (9, 7), (10, 6)):
                px[gx, gy] = (235, 255, 240)
                if gy > 6:
                    px[gx, gy - 1] = (175, 255, 200)
        elif kind == "warn":
            for yy in range(5, 9):
                px[cx, yy] = (255, 248, 220)
            px[cx, 10] = (255, 248, 220)
        else:  # info
            px[cx, 5] = (235, 248, 255)
            for yy in range(7, 11):
                px[cx, yy] = (235, 248, 255)
    elif kind == "print":
        # 3D printer gantry + hotend nozzle + printed part on bed
        d = ImageDraw.Draw(im)
        d.rectangle((2, 2, 12, 3), fill=ac)
        d.line([(2, 3), (2, 13)], fill=dim)
        d.line([(12, 3), (12, 13)], fill=dim)
        d.line([(2, 13), (12, 13)], fill=ac)
        d.rectangle((6, 4, 8, 6), fill=(230, 236, 245))
        px[7, 7] = (255, 190, 60)
        d.rectangle((5, 10, 9, 12), fill=ac)
    elif kind == "home":
        _draw_sensor_icon(im, "home")
    elif kind == "bolt":
        _draw_sensor_icon(im, "bolt")
    elif kind == "heart":
        rows = (
            ".RRR..RRR.",
            "RRRRRRRRRR",
            "RRRRRRRRRR",
            "RRRRRRRRRR",
            ".RRRRRRRR.",
            "..RRRRRR..",
            "...RRRR...",
            "....RR....",
        )
        for ry, r in enumerate(rows):
            for rx, ch in enumerate(r):
                if ch == "R":
                    px[2 + rx, 4 + ry] = ac
    else:  # bell
        rows = (
            "....YY....",
            "...YYYY...",
            "..YYYYYY..",
            "..YYYYYY..",
            "..YYYYYY..",
            ".YYYYYYYY.",
            "YYYYYYYYYY",
            "....WW....",
        )
        for ry, r in enumerate(rows):
            for rx, ch in enumerate(r):
                if ch == "Y":
                    px[2 + rx, 4 + ry] = ac
                elif ch == "W":
                    px[2 + rx, 4 + ry] = (235, 240, 250)
    return 15


def build_notify_media(payload: dict[str, Any]) -> dict[str, Any]:
    text = str(payload.get("text") or "Уведомление").strip()[:120] or "Уведомление"
    icon = str(payload.get("icon") or "bell").strip().lower()
    if icon not in NOTIFY_ICONS:
        icon = "bell"
    default_col = {"check": "30d158", "warn": "ff453a", "info": "0a84ff", "print": "00d4ff"}.get(icon, "ffb020")
    accent = _rgb(str(payload.get("color") or default_col), (255, 176, 32))
    fkey = kfonts.normalize_font(payload.get("font"))
    try:
        duration = max(3, min(120, int(payload.get("duration") or 10)))
    except (TypeError, ValueError):
        duration = 10

    x0 = 1 if icon == "none" else 15
    avail_w = W - 1 - x0
    fit_mask = kfonts.render_strip_mask(text, size=kfonts.FIXED_FONT_SIZE, font_key=fkey, panel_h=H)
    frames: list[Image.Image] = []
    iv = 110

    if fit_mask.width <= avail_w:
        tx = x0 + (avail_w - fit_mask.width) // 2
        for i in range(16):
            pulse = 0.72 + 0.28 * (0.5 + 0.5 * math.sin(i * 2.0 * math.pi / 16.0))
            fr = Image.new("RGB", (W, H), BLACK)
            _draw_notify_icon(fr, icon, accent, pulse=pulse)
            kfonts.paste_strip(fr, fit_mask, tx, accent, clip_x0=x0, clip_x1=W - 1)
            frames.append(fr)
    else:
        mask = kfonts.render_strip_mask(text, size=kfonts.FIXED_FONT_SIZE, font_key=fkey, panel_h=H)
        tw = mask.width
        total_travel = avail_w + tw
        n_scroll = max(24, min(140, int(round((total_travel / 22.0) * 1000.0 / iv))))
        for i in range(n_scroll):
            frac = i / float(max(1, n_scroll - 1))
            tx = int(round(x0 + avail_w - total_travel * frac))
            pulse = 0.78 + 0.22 * (0.5 + 0.5 * math.sin(i * 2.0 * math.pi / 16.0))
            fr = Image.new("RGB", (W, H), BLACK)
            _draw_notify_icon(fr, icon, accent, pulse=pulse)
            kfonts.paste_strip(fr, mask, tx, accent, clip_x0=x0, clip_x1=W)
            frames.append(fr)

    delay_cs = max(2, int(round(iv / 10.0)))
    pal = scene_presets.make_palette(frames, 16)
    gif = scene_presets._encode_gif_raw(frames, delay_cs, pal, use_delta=False)
    if len(gif) > 25500 and len(frames) > 8:
        frames = frames[::2]
        iv *= 2
        delay_cs = max(2, int(round(iv / 10.0)))
        pal = scene_presets.make_palette(frames, 16)
        gif = scene_presets._encode_gif_raw(frames, delay_cs, pal, use_delta=False)

    sp = Image.new("RGB", (W * len(frames), H), BLACK)
    for i, fr in enumerate(frames):
        sp.paste(fr, (i * W, 0))
    buf = io.BytesIO()
    sp.save(buf, "PNG")
    return {
        "gif": gif,
        "sprite": buf.getvalue(),
        "frames": len(frames),
        "interval_ms": iv,
        "duration": duration,
        "label": f"уведомление · {text[:24]}",
    }


# --------------------------------------------------------------------------- Pure-asyncio MQTT 3.1.1 client

def _enc_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 0x80
        out.append(b)
        if n == 0:
            break
    return bytes(out)


def _enc_utf8(s: str) -> bytes:
    raw = s.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


async def _read_mqtt_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    b0 = await reader.readexactly(1)
    header = b0[0]
    mult = 1
    rem_len = 0
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        rem_len += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            break
        mult *= 128
    body = await reader.readexactly(rem_len) if rem_len > 0 else b""
    return header, body


class HaMqttBridge:
    """Manages persistent MQTT 3.1.1 connection, HA Auto-Discovery & incoming commands."""

    def __init__(self) -> None:
        self.connected: bool = False
        self.last_error: str = ""
        self.messages_rx: int = 0
        self.last_seen: float = 0.0
        self._task: Optional[asyncio.Task] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._write_lock = asyncio.Lock()
        self._pkt_id: int = 1
        self._stop_ev = asyncio.Event()
        self.on_command: Optional[Callable[[str, str], Awaitable[None]]] = None
        self.get_initial_state: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None
        self.app_version: str = "0.13.0"

    def status(self) -> dict[str, Any]:
        cfg = load_mqtt_config()
        return {
            "enabled": cfg["enabled"],
            "connected": self.connected,
            "broker": f"{cfg['host']}:{cfg['port']}" if cfg["host"] else "",
            "topic_prefix": cfg["topic_prefix"],
            "discovery_prefix": cfg["discovery_prefix"],
            "messages_rx": self.messages_rx,
            "last_error": self.last_error,
            "last_seen": self.last_seen,
        }

    async def restart(self) -> None:
        await self.stop()
        cfg = load_mqtt_config()
        if cfg["enabled"] and cfg["host"]:
            self._stop_ev = asyncio.Event()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_ev.set()
        w = self._writer
        if w is not None:
            try:
                cfg = load_mqtt_config()
                await self._raw_publish(f"{cfg['topic_prefix']}/status", "offline", retain=True)
                w.write(b"\xe0\x00")
                await w.drain()
            except Exception:  # noqa: BLE001
                pass
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
        self._writer = None
        self.connected = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    def _next_id(self) -> int:
        self._pkt_id = (self._pkt_id % 65530) + 1
        return self._pkt_id

    async def _raw_publish(self, topic: str, payload: str, retain: bool = False) -> bool:
        w = self._writer
        if w is None or w.is_closing():
            return False
        body = _enc_utf8(topic) + payload.encode("utf-8")
        flags = 0x30 | (0x01 if retain else 0x00)
        pkt = bytes([flags]) + _enc_varint(len(body)) + body
        async with self._write_lock:
            try:
                w.write(pkt)
                await w.drain()
                return True
            except Exception:  # noqa: BLE001
                return False

    async def publish(self, subtopic: str, payload: Any, retain: bool = False) -> bool:
        if not self.connected:
            return False
        cfg = load_mqtt_config()
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        full = subtopic if "/" in subtopic and not subtopic.startswith("@") else f"{cfg['topic_prefix']}/{subtopic.lstrip('@')}"
        return await self._raw_publish(full, text, retain=retain)

    async def publish_panel_state(
        self,
        *,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        mode: Optional[str] = None,
        panel_connected: Optional[bool] = None,
        wifi_rssi: Optional[int] = None,
        ble_rssi: Optional[int] = None,
    ) -> None:
        if not self.connected:
            return
        cfg = load_mqtt_config()
        p = cfg["topic_prefix"]
        if power is not None or brightness is not None:
            st_obj: dict[str, Any] = {"state": "ON" if (True if power is None else power) else "OFF"}
            if brightness is not None:
                st_obj["brightness"] = max(1, min(100, int(brightness)))
            await self._raw_publish(f"{p}/light/state", json.dumps(st_obj), retain=True)
        if mode is not None and mode in HA_MODES:
            await self._raw_publish(f"{p}/mode/state", mode, retain=True)
        if panel_connected is not None:
            await self._raw_publish(f"{p}/diag/connected", "ON" if panel_connected else "OFF", retain=True)
        if wifi_rssi is not None and wifi_rssi < 0:
            await self._raw_publish(f"{p}/diag/wifi_rssi", str(int(wifi_rssi)), retain=True)
        if ble_rssi is not None and ble_rssi < 0:
            await self._raw_publish(f"{p}/diag/ble_rssi", str(int(ble_rssi)), retain=True)

    async def _subscribe(self, topics: list[str]) -> None:
        w = self._writer
        if w is None or not topics:
            return
        pid = self._next_id()
        body = bytearray(struct.pack("!H", pid))
        for t in topics:
            if t:
                body += _enc_utf8(t) + b"\x00"
        pkt = b"\x82" + _enc_varint(len(body)) + bytes(body)
        async with self._write_lock:
            w.write(pkt)
            await w.drain()

    async def _publish_discovery(self, cfg: dict[str, Any]) -> None:
        dp = cfg["discovery_prefix"]
        p = cfg["topic_prefix"]
        node = f"kled_{p.replace('/', '_')}"
        dev = {
            "identifiers": [node],
            "name": cfg["device_name"],
            "manufacturer": "kLed",
            "model": "PixelJoy 64×16 BLE LED Matrix",
            "sw_version": self.app_version,
        }
        entities: list[tuple[str, str, dict[str, Any]]] = [
            ("light", "panel", {
                "name": "Экран",
                "unique_id": f"{node}_light",
                "schema": "json",
                "brightness": True,
                "brightness_scale": 100,
                "state_topic": f"{p}/light/state",
                "command_topic": f"{p}/light/set",
                "availability_topic": f"{p}/status",
                "icon": "mdi:led-strip-variant",
                "device": dev,
            }),
            ("select", "mode", {
                "name": "Режим",
                "unique_id": f"{node}_mode",
                "options": HA_MODES,
                "state_topic": f"{p}/mode/state",
                "command_topic": f"{p}/mode/set",
                "availability_topic": f"{p}/status",
                "icon": "mdi:view-carousel-outline",
                "device": dev,
            }),
            ("text", "notify", {
                "name": "Уведомление",
                "unique_id": f"{node}_notify",
                "command_topic": f"{p}/notify",
                "state_topic": f"{p}/notify/state",
                "availability_topic": f"{p}/status",
                "max": 120,
                "icon": "mdi:message-badge-outline",
                "device": dev,
            }),
            ("button", "dismiss", {
                "name": "Сбросить оверлей",
                "unique_id": f"{node}_dismiss",
                "command_topic": f"{p}/dismiss",
                "availability_topic": f"{p}/status",
                "icon": "mdi:bell-cancel-outline",
                "device": dev,
            }),
            ("binary_sensor", "connected", {
                "name": "Связь с панелью",
                "unique_id": f"{node}_ble_conn",
                "device_class": "connectivity",
                "state_topic": f"{p}/diag/connected",
                "payload_on": "ON",
                "payload_off": "OFF",
                "availability_topic": f"{p}/status",
                "device": dev,
            }),
            ("sensor", "wifi_rssi", {
                "name": "Wi-Fi шлюза",
                "unique_id": f"{node}_wifi_rssi",
                "device_class": "signal_strength",
                "unit_of_measurement": "dBm",
                "state_topic": f"{p}/diag/wifi_rssi",
                "availability_topic": f"{p}/status",
                "device": dev,
            }),
            ("sensor", "ble_rssi", {
                "name": "BLE панели",
                "unique_id": f"{node}_ble_rssi",
                "device_class": "signal_strength",
                "unit_of_measurement": "dBm",
                "state_topic": f"{p}/diag/ble_rssi",
                "availability_topic": f"{p}/status",
                "device": dev,
            }),
        ]
        for comp, oid, payload in entities:
            await self._raw_publish(f"{dp}/{comp}/{node}/{oid}/config", json.dumps(payload, ensure_ascii=False), retain=True)

    async def refresh_sensor_subscriptions(self) -> None:
        if not self.connected:
            return
        sst = load_sensors()
        topics: list[str] = []
        for c in sst.get("cards") or []:
            for k in ("line1_topic", "line2_topic"):
                t = str(c.get(k) or "").strip()
                if t and t not in topics:
                    topics.append(t)
        if topics:
            await self._subscribe(topics)

    async def _run_loop(self) -> None:
        backoff = 2.0
        while not self._stop_ev.is_set():
            cfg = load_mqtt_config()
            if not cfg["enabled"] or not cfg["host"]:
                break
            writer: Optional[asyncio.StreamWriter] = None
            ping_task: Optional[asyncio.Task] = None
            try:
                ssl_ctx = ssl.create_default_context() if cfg["tls"] else None
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(cfg["host"], cfg["port"], ssl=ssl_ctx),
                    timeout=8.0,
                )
                self._writer = writer
                p = cfg["topic_prefix"]
                client_id = f"kled-{p}-{int(time.time()) % 100000}"
                will_topic = f"{p}/status"
                will_msg = b"offline"

                flags = 0x02 | 0x04 | 0x20  # CleanSession + WillFlag + WillRetain
                payload = bytearray(_enc_utf8(client_id))
                payload += _enc_utf8(will_topic)
                payload += struct.pack("!H", len(will_msg)) + will_msg
                if cfg["username"]:
                    flags |= 0x80
                    payload += _enc_utf8(cfg["username"])
                    if cfg["password"]:
                        flags |= 0x40
                        payload += _enc_utf8(cfg["password"])

                vhdr = _enc_utf8("MQTT") + bytes([0x04, flags]) + struct.pack("!H", 30)
                rem = vhdr + bytes(payload)
                writer.write(b"\x10" + _enc_varint(len(rem)) + rem)
                await writer.drain()

                hdr, body = await asyncio.wait_for(_read_mqtt_packet(reader), timeout=8.0)
                if (hdr & 0xF0) != 0x20 or len(body) < 2 or body[1] != 0:
                    rc = body[1] if len(body) >= 2 else -1
                    raise RuntimeError(f"MQTT CONNACK rejected (code {rc})")

                self.connected = True
                self.last_error = ""
                self.last_seen = time.time()
                backoff = 2.0

                await self._raw_publish(f"{p}/status", "online", retain=True)
                await self._publish_discovery(cfg)
                await self._subscribe([f"{p}/light/set", f"{p}/mode/set", f"{p}/notify", f"{p}/dismiss"])
                await self.refresh_sensor_subscriptions()

                if self.get_initial_state is not None:
                    init_st = await self.get_initial_state()
                    await self.publish_panel_state(**init_st)

                async def _pinger() -> None:
                    while not self._stop_ev.is_set() and self.connected:
                        await asyncio.sleep(20.0)
                        async with self._write_lock:
                            if self._writer and not self._writer.is_closing():
                                self._writer.write(b"\xc0\x00")
                                await self._writer.drain()

                ping_task = asyncio.create_task(_pinger())

                while not self._stop_ev.is_set():
                    hdr, body = await asyncio.wait_for(_read_mqtt_packet(reader), timeout=65.0)
                    self.last_seen = time.time()
                    ptype = hdr & 0xF0
                    if ptype == 0x30:  # PUBLISH
                        qos = (hdr >> 1) & 0x03
                        if len(body) < 2:
                            continue
                        tlen = struct.unpack("!H", body[:2])[0]
                        off = 2 + tlen
                        topic = body[2:off].decode("utf-8", errors="replace")
                        if qos > 0:
                            if len(body) < off + 2:
                                continue
                            pid = body[off:off + 2]
                            off += 2
                            async with self._write_lock:
                                writer.write(b"\x40\x02" + pid)
                                await writer.drain()
                        msg = body[off:].decode("utf-8", errors="replace")
                        self.messages_rx += 1
                        await self._handle_incoming(p, topic, msg)
                    elif ptype == 0xD0:  # PINGRESP
                        pass
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
            finally:
                self.connected = False
                self._writer = None
                if ping_task is not None:
                    ping_task.cancel()
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:  # noqa: BLE001
                        pass
            if not self._stop_ev.is_set():
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 1.7)

    async def _handle_incoming(self, prefix: str, topic: str, msg: str) -> None:
        # 1) Check sensor topics first
        sst = load_sensors()
        sensor_changed = False
        for card in sst.get("cards") or []:
            if card.get("line1_topic") and topic == card["line1_topic"]:
                nv = extract_sensor_text(msg, str(card.get("line1_json_key") or ""), str(card.get("line1_suffix") or ""))
                if nv != card.get("line1_value"):
                    card["line1_value"] = nv
                    sensor_changed = True
            if card.get("line2_topic") and topic == card["line2_topic"]:
                nv2 = extract_sensor_text(msg, str(card.get("line2_json_key") or ""), str(card.get("line2_suffix") or ""))
                if nv2 != card.get("line2_value"):
                    card["line2_value"] = nv2
                    sensor_changed = True
        if sensor_changed:
            sst["last_key"] = ""
            save_sensors(sst)
            if self.on_command is not None:
                await self.on_command("sensors_updated", "")

        # 2) Check kLed control commands
        if self.on_command is None:
            return
        if topic == f"{prefix}/light/set":
            await self.on_command("light_set", msg)
        elif topic == f"{prefix}/mode/set":
            await self.on_command("mode_set", msg.strip())
        elif topic == f"{prefix}/notify":
            await self._raw_publish(f"{prefix}/notify/state", msg[:120], retain=False)
            await self.on_command("notify", msg)
        elif topic == f"{prefix}/dismiss":
            await self.on_command("dismiss", msg)


mqtt_bridge = HaMqttBridge()

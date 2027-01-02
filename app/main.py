"""kLed web panel: FastAPI backend that proxies to the BLE bridge on the host."""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import io
import json
import math
import os
import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, available_timezones
from pathlib import Path
from typing import Optional, Union

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from PIL import Image

from . import astro, bridge, clocks, eco, extras, fonts as kfonts, ha_mqtt, imaging, presets, splash as connect_splash, status_presets as spresets, timers, weather

TEXT_EFFECTS = [
    {"id": "auto", "name": "Авто (по ширине: статика / бегущая)"},
    {"id": "scroll_left", "name": "Бегущая строка влево"},
    {"id": "scroll_right", "name": "Бегущая строка вправо"},
    {"id": "blink", "name": "Мигание"},
    {"id": "typewriter", "name": "Печатная машинка"},
    {"id": "slide", "name": "Пролистывание"},
    {"id": "decode", "name": "Декодирование"},
    {"id": "scanline", "name": "Сканирование"},
    {"id": "wave", "name": "Волна"},
    {"id": "pulse", "name": "Дыхание"},
    {"id": "glitch", "name": "Глитч"},
    {"id": "hue", "name": "Перелив цвета"},
    {"id": "reveal", "name": "Проявление"},
]
FX_IDS = {"blink", "typewriter", "slide", "decode", "scanline", "wave", "pulse", "glitch", "hue", "reveal"}

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
# Human version (footer, manifest, /api/version) and content hash used as ?version= on every
# static asset (app.js?version=..., style.css?version=..., manifest, icons, service worker).
APP_VERSION = "0.19.1"
_ASSET_FILES = (
    "index.html", "i18n.js", "app.js", "style.css", "manifest.webmanifest", "service-worker.js",
    "icons/icon-192.png", "icons/icon-512.png", "icons/icon-maskable-512.png",
    "icons/apple-touch-icon.png", "icons/favicon-32.png", "icons/favicon.ico",
)


def _compute_asset_version() -> str:
    h = hashlib.sha256()
    for rel in _ASSET_FILES:
        path = WEB_DIR / rel
        try:
            h.update(rel.encode("utf-8"))
            h.update(path.read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:10]


ASSET_VERSION = _compute_asset_version()


def _render_web_template(text: str) -> str:
    return text.replace("__ASSET_VERSION__", ASSET_VERSION).replace("__APP_VERSION__", APP_VERSION)


DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
SETTINGS_FILE = DATA_DIR / "settings.json"
DEFAULT_TZ = os.environ.get("TZ") or "Europe/Moscow"
POPULAR_TZ = [
    "Europe/Kaliningrad", "Europe/Moscow", "Europe/Samara", "Asia/Yekaterinburg",
    "Asia/Omsk", "Asia/Novosibirsk", "Asia/Krasnoyarsk", "Asia/Irkutsk",
    "Asia/Yakutsk", "Asia/Vladivostok", "Asia/Magadan", "Asia/Kamchatka",
    "UTC", "Europe/Minsk", "Europe/Kyiv", "Asia/Almaty", "Asia/Tbilisi",
    "Asia/Yerevan", "Asia/Baku", "Asia/Tashkent", "Europe/Berlin", "Europe/London",
    "Europe/Istanbul", "Europe/Belgrade", "Asia/Dubai", "Asia/Bangkok", "America/New_York",
    "America/Los_Angeles",
]


_ALL_TIMEZONES: frozenset[str] = frozenset(available_timezones())
_ALL_TIMEZONES_SORTED: tuple[str, ...] = tuple(sorted(_ALL_TIMEZONES))
_settings_cache: tuple[float, dict] | None = None


def _load_settings() -> dict:
    global _settings_cache
    try:
        mtime = SETTINGS_FILE.stat().st_mtime
    except OSError:
        mtime = -1.0
    if _settings_cache is not None and _settings_cache[0] == mtime:
        return dict(_settings_cache[1])
    try:
        st = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if mtime >= 0 else {}
        if not isinstance(st, dict):
            st = {}
    except Exception:  # noqa: BLE001
        st = {}
    if not st.get("tz") or st["tz"] not in _ALL_TIMEZONES:
        st["tz"] = DEFAULT_TZ if DEFAULT_TZ in _ALL_TIMEZONES else "UTC"
    st["lang"] = extras.normalize_lang(st.get("lang"))
    try:
        st["brightness"] = max(1, min(100, int(st.get("brightness", 80))))
    except Exception:  # noqa: BLE001
        st["brightness"] = 80
    st["power"] = bool(st.get("power", True))
    st["flip"] = bool(st.get("flip", True))  # True = standard mounting (cable on the right, hardware 180°)
    try:
        st["speed"] = max(0, min(100, int(st.get("speed", 25))))
    except Exception:  # noqa: BLE001
        st["speed"] = 25
    _settings_cache = (mtime, dict(st))
    return st


def _save_settings(st: dict) -> None:
    global _settings_cache
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    try:
        mtime = SETTINGS_FILE.stat().st_mtime
    except OSError:
        mtime = -1.0
    _settings_cache = (mtime, dict(st))


def _ui_lang(explicit: Optional[str] = None) -> str:
    """Saved UI/panel language: English primary (default), Russian after user selection."""
    raw = explicit if explicit is not None else _load_settings().get("lang")
    return extras.normalize_lang(raw)


def _panel_power_on() -> bool:
    """Background content pushes are paused while the panel screen is switched off.

    Uploading GIFs to a powered-off panel is slow (the panel does not acknowledge file
    transfers) and floods the single-threaded gateway — the screen stays off until the
    user turns power back on.
    """
    try:
        return bool(_load_settings().get("power", True))
    except Exception:  # noqa: BLE001
        return True


def _tz_name() -> str:
    return _load_settings().get("tz", "UTC")


def _now_local() -> datetime:
    """Wall-clock time in the configured timezone (naive, for clocks.render_frame)."""
    return datetime.now(ZoneInfo(_tz_name())).replace(tzinfo=None)


def _tz_offset_label(name: str) -> str:
    try:
        off = datetime.now(ZoneInfo(name)).utcoffset()
        if off is None:
            return name
        total = int(off.total_seconds())
        sign = "+" if total >= 0 else "-"
        total = abs(total)
        return f"UTC{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"
    except Exception:  # noqa: BLE001
        return ""

app = FastAPI(title="kLed Web", version="0.4.0")


def _http(e: bridge.BridgeError) -> HTTPException:
    code = e.status if e.status in (400, 404, 409, 502, 503) else 502
    return HTTPException(code, e.detail)


async def bpost(path: str, payload: dict):
    try:
        return await bridge.post_json(path, payload)
    except bridge.BridgeError as e:
        raise _http(e)


async def bfile(path: str, data: bytes, filename: str, extra: dict[str, str]):
    try:
        return await bridge.call(
            "POST",
            path,
            files={"file": (filename, data, "application/octet-stream")},
            data=extra,
        )
    except bridge.BridgeError as e:
        raise _http(e)


class GatewayTransportReq(BaseModel):
    transport: str = "local"


class GatewayConfigReq(BaseModel):
    ip: str = ""


class GatewayScanReq(BaseModel):
    timeout_ms: int = 4000


class GatewayConnectReq(BaseModel):
    address: str
    name: Optional[str] = None


@app.get("/api/gateway")
async def gateway_get():
    try:
        return await bridge.call("GET", "/gateway")
    except bridge.BridgeError as e:
        raise _http(e)


@app.post("/api/gateway/config")
async def gateway_config(req: GatewayConfigReq):
    try:
        res = await bridge.call("POST", "/gateway/config", json={"ip": req.ip})
        asyncio.create_task(_sync_alarms_to_gateway(force=True))
        asyncio.create_task(_sync_sleep_to_gateway(force=True))
        return res
    except bridge.BridgeError as e:
        raise _http(e)


@app.post("/api/gateway/scan")
async def gateway_scan(req: GatewayScanReq):
    try:
        return await bridge.call("POST", "/gateway/scan", json={"timeout_ms": req.timeout_ms})
    except bridge.BridgeError as e:
        raise _http(e)


@app.post("/api/gateway/connect")
async def gateway_connect(req: GatewayConnectReq):
    try:
        res = await bridge.call("POST", "/gateway/connect",
                                 json={"address": req.address, "name": req.name})
        asyncio.create_task(_sync_alarms_to_gateway(force=True))
        asyncio.create_task(_sync_sleep_to_gateway(force=True))
        return res
    except bridge.BridgeError as e:
        raise _http(e)


@app.post("/api/gateway/transport")
async def gateway_transport(req: GatewayTransportReq):
    try:
        return await bridge.call("POST", "/gateway/transport", json={"transport": req.transport})
    except bridge.BridgeError as e:
        raise _http(e)


@app.post("/api/gateway/ota")
async def gateway_ota_upload(file: UploadFile = File(...)):
    raw = await file.read()
    try:
        return await bridge.call(
            "POST",
            "/gateway/ota",
            files={"file": (file.filename or "firmware.bin", raw, "application/octet-stream")},
        )
    except bridge.BridgeError as e:
        raise _http(e)


class GatewayBuiltinOtaReq(BaseModel):
    board_id: str


def _load_webflash_catalog() -> dict:
    cpath = WEB_DIR / "firmware" / "catalog.json"
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("boards"), list):
            return raw
    except Exception:  # noqa: BLE001
        pass
    return {"fw_version": "2.9.0", "improv": True, "boards": []}


def _read_webflash_factory_bytes(board_id: str) -> tuple[bytes, str]:
    cat = _load_webflash_catalog()
    fw_ver = str(cat.get("fw_version") or "2.9.0")
    hit = next((b for b in (cat.get("boards") or []) if isinstance(b, dict) and b.get("id") == board_id), None)
    if not hit:
        raise HTTPException(404, "неизвестный профиль платы")
    gz_path = WEB_DIR / "firmware" / str(hit.get("file") or "")
    if not gz_path.is_file():
        raise HTTPException(404, "образ прошивки ещё не собран")
    return gzip.decompress(gz_path.read_bytes()), fw_ver


def _extract_ota_bytes_from_factory(factory_raw: bytes) -> bytes:
    # ESP32 / ESP32-S3 / ESP32-C3 factory image has bootloader + partition table + boot_app0
    # in 0x00000..0x0FFFF and the exact OTA app0 image starting at 0x10000 (magic 0xE9).
    if len(factory_raw) <= 0x10000 + 65536:
        raise HTTPException(500, "некорректный размер заводского образа прошивки")
    ota = factory_raw[0x10000:]
    if ota[0] != 0xE9:
        raise HTTPException(500, "некорректный OTA-раздел в образе прошивки")
    return ota


@app.get("/api/gateway/webflash/catalog")
async def gateway_webflash_catalog():
    cat = _load_webflash_catalog()
    fw_dir = WEB_DIR / "firmware"
    boards = []
    for b in cat.get("boards") or []:
        if not isinstance(b, dict):
            continue
        fn = str(b.get("file") or "")
        avail = bool(fn and (fw_dir / fn).is_file())
        boards.append({
            **b,
            "available": avail,
            "ota_available": avail,
        })
    return {**cat, "boards": boards}


@app.get("/api/gateway/webflash/{board_id}/factory.bin")
async def gateway_webflash_factory_bin(board_id: str):
    raw, fw_ver = await asyncio.to_thread(_read_webflash_factory_bytes, board_id)
    return Response(
        content=raw,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="kled-gateway-{board_id}-v{fw_ver}-factory.bin"',
            "Cache-Control": "no-cache",
        },
    )


@app.get("/api/gateway/webflash/{board_id}/ota.bin")
async def gateway_webflash_ota_bin(board_id: str):
    factory_raw, fw_ver = await asyncio.to_thread(_read_webflash_factory_bytes, board_id)
    ota = _extract_ota_bytes_from_factory(factory_raw)
    return Response(
        content=ota,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="kled-gateway-{board_id}-v{fw_ver}-ota.bin"',
            "Cache-Control": "no-cache",
        },
    )


@app.post("/api/gateway/ota/builtin")
async def gateway_ota_builtin(req: GatewayBuiltinOtaReq):
    factory_raw, fw_ver = await asyncio.to_thread(_read_webflash_factory_bytes, req.board_id)
    ota = _extract_ota_bytes_from_factory(factory_raw)
    fname = f"kled-gateway-{req.board_id}-v{fw_ver}-ota.bin"
    try:
        res = await bridge.call(
            "POST",
            "/gateway/ota",
            files={"file": (fname, ota, "application/octet-stream")},
        )
        return {**(res if isinstance(res, dict) else {"ok": True}), "board_id": req.board_id, "fw_version": fw_ver}
    except bridge.BridgeError as e:
        raise _http(e)


class ConnectReq(BaseModel):
    name: Optional[str] = "P0AE"
    address: Optional[str] = None
    timeout: float = Field(default=10.0, ge=2, le=30)


class PowerReq(BaseModel):
    on: bool = True


class BrightnessReq(BaseModel):
    level: int = Field(ge=1, le=100)


class FlipReq(BaseModel):
    flip: bool = False


class SpeedReq(BaseModel):
    speed: int = Field(ge=0, le=100)


class TextReq(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    color: str = "00ff88"
    speed: int = Field(default=25, ge=0, le=100)
    rainbow: Optional[int] = Field(default=None, ge=0, le=255)
    font_path: Optional[str] = None
    font_size: int = Field(default=16, ge=6, le=32)
    mode: Optional[int] = Field(default=None, ge=0, le=12)
    effect: str = "auto"
    once: bool = False


class ClockReq(BaseModel):
    # str = style id; int = legacy numeric index from older cached UI
    style: Union[str, int] = "minimal"
    h24: bool = True
    color: str = "00ff88"


class SceneReq(BaseModel):
    id: str
    speed: int = Field(default=25, ge=0, le=100)
    save: bool = True


class PixelsReq(BaseModel):
    pixels: dict[str, str] = Field(default_factory=dict)
    save: bool = True


class TextPreviewReq(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    color: str = "ffffff"
    rainbow: bool = False
    font_path: Optional[str] = None
    font_size: int = Field(default=16, ge=6, le=32)
    effect: str = "auto"
    speed: int = Field(default=25, ge=0, le=100)
    once: bool = False


# --------------------------------------------------------------------------- panel / connection

@app.get("/api/version")
async def version_info():
    return {"version": APP_VERSION, "asset_version": ASSET_VERSION,
            "query": "?version=" + ASSET_VERSION}


@app.get("/api/health")
async def health():
    try:
        br = await bridge.call("GET", "/health")
    except bridge.BridgeError as e:
        return {"ok": True, "bridge": {"ok": False, "error": e.detail}}
    return {"ok": True, "bridge": br}


@app.get("/api/status")
async def status():
    try:
        st = await bridge.status()
        st["bridge"] = True
        return st
    except bridge.BridgeError as e:
        return {"connected": False, "bridge": False, "error": e.detail}


@app.get("/api/scan")
async def scan(timeout: float = 8.0):
    try:
        return await bridge.call("GET", "/scan", params={"timeout": timeout})
    except bridge.BridgeError as e:
        raise _http(e)


@app.post("/api/connect")
async def connect(req: ConnectReq):
    global _panel_ready
    res = await bpost("/connect", req.model_dump())
    _cancel_connect_splash()
    _panel_ready = True
    _schedule_after_connect()
    await asyncio.sleep(0)  # let the splash state become active before the response returns
    return res


DISCONNECT_SPLASH_HOLD_S = 1.6
OFFLINE_BRIGHTNESS = 1


def _disconnect_mode_keeps_offline() -> bool:
    """True for modes that cannot run without the server: clock, timer, ПОМОДОРО, presets.

    They are replaced by the static «ОФФЛАЙН» label at minimum brightness on disconnect.
    Scenes, animated text/GIF, static text and pixels keep running on the panel as-is.
    """
    t = _load_timer()
    if t.get("running") or t.get("paused") or t.get("fired"):
        return True
    if _pstate().get("active"):
        return True
    if _load_clock().get("enabled"):
        return True
    if weather.load_state().get("active"):
        return True
    if astro.load_state().get("active"):
        return True
    if eco.load_state().get("active"):
        return True
    if ha_mqtt.load_sensors().get("active"):
        return True
    if extras.load_events().get("active"):
        return True
    if extras.load_finance().get("active"):
        return True
    plst = extras.load_playlist()
    if plst.get("active") and plst.get("steps"):
        step = plst["steps"][plst["current"] % len(plst["steps"])]
        if step.get("type") != "scene":
            return True
    ps = _load_panel_state()
    if not isinstance(ps, dict):
        return True
    if ps.get("kind") in ("clock", "preset", "weather", "astro", "eco", "sensors", "events", "finance"):
        return True
    if ps.get("kind") == "text" and (ps.get("payload") or {}).get("once"):
        return True  # finished one-shot text has nothing left to keep
    return False


@app.post("/api/disconnect")
async def disconnect():
    """Show the farewell animation briefly, then leave the right screen on the panel and release BLE.

    * clock / timer / ПОМОДОРО / presets -> static «ОФФЛАЙН» label at minimum brightness;
    * scene / animated text / GIF -> continues playing on the panel;
    * static text / pixels -> stay as they are;
    * nothing saved -> «ОФФЛАЙН» label at minimum brightness.
    """
    global _panel_ready
    await _stop_after_connect()
    anim = connect_splash.build_disconnect()
    # Generous holder: background tickers must stay off until BLE is actually released.
    gen = _start_overlay(30.0)
    try:
        shown = False
        try:
            bst = await bridge.status()
            st = _load_settings()
            if bst.get("connected") and st.get("power", True):
                # Lift brightness for the farewell animation; the final brightness is set below.
                try:
                    await bridge.post_json("/brightness",
                                           {"level": max(int(st["brightness"]), connect_splash.MIN_BRIGHTNESS)})
                except bridge.BridgeError:
                    pass
                await bridge.call("POST", "/gif",
                                  files={"file": ("disconnect.gif", anim["gif"], "image/gif")},
                                  data={"speed": "600", "raw": "true"})
                shown = True
        except bridge.BridgeError:
            pass
        if shown:
            # Keep BLE connected while the animation plays so the panel actually shows it.
            await asyncio.sleep(DISCONNECT_SPLASH_HOLD_S)
            try:
                if _disconnect_mode_keeps_offline():
                    # Clock/timer/ПОМОДОРО/presets (or nothing saved): leave the offline label
                    # at the minimum panel brightness instead of a frozen last frame.
                    png = connect_splash.build_offline_png()
                    try:
                        await bridge.post_json("/brightness", {"level": OFFLINE_BRIGHTNESS})
                    except bridge.BridgeError:
                        pass
                    await bridge.call("POST", "/image",
                                      files={"file": ("offline.png", png, "image/png")},
                                      data={"fit": "stretch"})
                else:
                    # Scene / animated text / GIF / static text / pixels keep going on the panel.
                    await _apply_saved_hardware()
                    await _restore_last_content(immediate=True)
                await asyncio.sleep(0.4)  # let the panel apply the last command before BLE closes
            except Exception:  # noqa: BLE001
                pass
        res = await bpost("/disconnect", {})
        _panel_ready = False
        return res
    finally:
        _end_overlay(gen)


@app.get("/api/disconnect/splash/sprite")
async def disconnect_splash_sprite():
    anim = connect_splash.build_disconnect()
    return Response(content=anim["sprite"], media_type="image/png",
                    headers={"X-Frames": str(anim["frames"]),
                             "X-Interval": str(anim["interval_ms"]),
                             "Cache-Control": "no-store"})


@app.get("/api/disconnect/splash.gif")
async def disconnect_splash_gif():
    anim = connect_splash.build_disconnect()
    return Response(content=anim["gif"], media_type="image/gif",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/connect/splash")
async def connect_splash_status():
    rem = max(0.0, _splash_until - time.time())
    return {"active": rem > 0.0, "remaining_ms": int(round(rem * 1000)),
            "duration_ms": int(round(connect_splash.DURATION_S * 1000))}


@app.get("/api/connect/splash/sprite")
async def connect_splash_sprite():
    anim = connect_splash.build_splash()
    return Response(content=anim["sprite"], media_type="image/png",
                    headers={"X-Frames": str(anim["frames"]),
                             "X-Interval": str(anim["interval_ms"]),
                             "Cache-Control": "no-store"})


@app.get("/api/connect/splash.gif")
async def connect_splash_gif():
    anim = connect_splash.build_splash()
    return Response(content=anim["gif"], media_type="image/gif",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/power")
async def power(req: PowerReq):
    # Save the desired web state even while the panel is offline; /api/connect re-applies it.
    st = _load_settings()
    st["power"] = bool(req.on)
    _save_settings(st)
    asyncio.create_task(ha_mqtt.mqtt_bridge.publish_panel_state(power=bool(req.on), brightness=int(st.get("brightness", 80))))
    try:
        res = await bpost("/power", req.model_dump())
        if req.on:
            # Panel ignores SET_FLIP while its power is off, so re-apply orientation after power-on.
            try:
                await bpost("/flip", {"flip": bool(st.get("flip", False))})
            except HTTPException:
                pass
            # Tickers were paused while power was off: bring the active mode back after the
            # panel wakes up (immediately after SET_LIGHT the panel is still initialising its
            # display and would stall the first GIF upload for tens of seconds).
            async def _restore_after_power_on() -> None:
                await asyncio.sleep(1.6)
                try:
                    await _restore_last_content(immediate=True)
                except Exception:  # noqa: BLE001
                    pass
            asyncio.create_task(_restore_after_power_on())
        return res
    except HTTPException as e:
        if e.status_code == 409:
            return {"ok": True, "pending": True, "on": bool(req.on)}
        raise


@app.post("/api/brightness")
async def brightness(req: BrightnessReq):
    st = _load_settings()
    st["brightness"] = int(req.level)
    _save_settings(st)
    asyncio.create_task(_sync_alarms_to_gateway(force=True))
    asyncio.create_task(_sync_sleep_to_gateway(force=True))
    asyncio.create_task(ha_mqtt.mqtt_bridge.publish_panel_state(power=bool(st.get("power", True)), brightness=int(req.level)))
    try:
        return await bpost("/brightness", req.model_dump())
    except HTTPException as e:
        if e.status_code == 409:
            return {"ok": True, "pending": True, "level": int(req.level)}
        raise


@app.post("/api/flip")
async def set_flip(req: FlipReq):
    """Save panel orientation (normal / 180°) and apply it immediately when the panel is online."""
    st = _load_settings()
    st["flip"] = bool(req.flip)
    _save_settings(st)
    asyncio.create_task(_sync_alarms_to_gateway(force=True))
    asyncio.create_task(_sync_sleep_to_gateway(force=True))
    pushed = False
    try:
        await bpost("/flip", {"flip": bool(req.flip)})
        pushed = True
    except HTTPException as e:
        if e.status_code not in (409, 502):
            raise
    return {"ok": True, "flip": bool(req.flip), "pushed": pushed}


@app.post("/api/speed")
async def set_speed(req: SpeedReq):
    st = _load_settings()
    st["speed"] = int(req.speed)
    _save_settings(st)
    try:
        await _apply_global_speed(int(req.speed))
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "speed": int(req.speed)}


# --------------------------------------------------------------------------- content

@app.get("/api/fonts")
async def fonts_list():
    return {"fonts": kfonts.FONT_OPTIONS, "default": kfonts.DEFAULT_FONT}


@app.get("/api/text/effects")
async def text_effects():
    return TEXT_EFFECTS


@app.post("/api/text/preview")
async def text_preview(req: TextPreviewReq):
    async def fx_preview(effect: str):
        try:
            r = await bridge.call_raw("POST", "/text/fx/preview", json={
                "text": req.text, "color": req.color, "effect": effect,
                "speed": req.speed, "rainbow": req.rainbow,
                "font_path": req.font_path, "font_size": req.font_size,
                "once": req.once,
            })
        except bridge.BridgeError as e:
            raise _http(e)
        return Response(content=r.content, media_type="image/png", headers={
            "X-Mode": "fx",
            "X-Effect": effect,
            "X-Frames": r.headers.get("x-frames", ""),
            "X-Interval": r.headers.get("x-interval", ""),
        })

    if req.effect in FX_IDS:
        return await fx_preview(req.effect)

    # native static path: get the strip and its width first
    try:
        r = await bridge.call_raw("POST", "/text/preview", json={
            "text": req.text, "color": req.color, "rainbow": req.rainbow,
            "font_path": req.font_path, "font_size": req.font_size,
        })
    except bridge.BridgeError as e:
        raise _http(e)
    width = int(r.headers.get("x-text-width") or 0)
    pw, _ = await bridge.panel_size()
    # Scrolling effects (and auto for long text) preview the exact GIF frames used on the panel.
    if req.effect == "scroll_left":
        return await fx_preview("scroll_left")
    if req.effect == "scroll_right":
        return await fx_preview("scroll_right")
    if width > pw:
        return await fx_preview("scroll_left")
    return Response(content=r.content, media_type="image/png",
                    headers={"X-Mode": "strip", "X-Text-Width": str(width)})


_once_task: asyncio.Task | None = None


def _cancel_once_task() -> None:
    global _once_task
    if _once_task is not None and not _once_task.done():
        _once_task.cancel()
    _once_task = None


def _schedule_once_stop(final_png_b64: str | None, cycle_s: float) -> None:
    """After a one-shot animation finishes, turn the panel off (dark screen)."""
    global _once_task
    _cancel_once_task()

    async def _wait_and_stop() -> None:
        await asyncio.sleep(max(0.15, float(cycle_s) - 0.06))
        try:
            w, h = await bridge.panel_size()
            black = timers.frame_png("fired", color="000000", w=w, h=h, blink_on=False)
            await bridge.call(
                "POST",
                "/image",
                files={"file": ("once_end.png", black, "image/png")},
                data={"fit": "stretch"},
            )
        except Exception:  # noqa: BLE001
            pass

    _once_task = asyncio.create_task(_wait_and_stop())


_stream_state: dict | None = None
_stream_lock = asyncio.Lock()
_text_loop: dict | None = None


def _stop_text_loop() -> None:
    global _text_loop
    _text_loop = None


def _start_text_loop(payload: dict, res: dict | None) -> None:
    """Restart native hardware scrolling when the line has fully exited the panel."""
    global _text_loop
    _stop_text_loop()
    if not isinstance(res, dict):
        return
    if res.get("render") != "native" or res.get("mode") not in (1, 2):
        return
    cyc = res.get("cycle_s")
    if cyc is None:
        return
    cyc = max(0.8, float(cyc))
    p = dict(payload)
    p.pop("once", None)
    _text_loop = {"payload": p, "cycle_s": cyc, "next_at": time.time() + cyc, "busy": False}


async def _text_loop_ticker() -> None:
    while True:
        st = _text_loop
        if st and not st.get("busy") and not _splash_active() and time.time() >= float(st.get("next_at", 0)):
            st["busy"] = True
            try:
                res = await bpost("/text", st["payload"])
                if isinstance(res, dict) and res.get("render") == "native":
                    st["cycle_s"] = max(0.8, float(res.get("cycle_s", st["cycle_s"])))
            except Exception:  # noqa: BLE001
                pass
            finally:
                if _text_loop is st:
                    st["busy"] = False
                    st["next_at"] = time.time() + float(st["cycle_s"])
        await asyncio.sleep(0.05)


def _stop_stream() -> None:
    global _stream_state
    _stream_state = None


async def _send_png_to_panel(png: bytes) -> bool:
    try:
        await bridge.call("POST", "/image", files={"file": ("frame.png", png, "image/png")},
                          data={"fit": "stretch"})
        return True
    except bridge.BridgeError:
        return False


async def _start_stream(frames_png: list[bytes], interval_ms: int, once: bool = False) -> bool:
    """Start server-driven PNG animation (web preview gets same frames + interval)."""
    global _stream_state
    if not frames_png:
        return False
    interval = max(0.02, float(interval_ms) / 1000.0)
    now = time.time()
    _stream_state = {
        "frames": frames_png,
        "interval": interval,
        "once": bool(once),
        "start": now,
        "idx": 0,
        "sent": 0,
        "next_at": now,
    }
    ok = await _send_png_to_panel(frames_png[0])
    _stream_state["idx"] = 1 % len(frames_png)
    _stream_state["sent"] = 1
    _stream_state["next_at"] = time.time() + interval
    return ok


async def _push_stream() -> bool:
    global _stream_state
    if _splash_active():
        return False
    st = _stream_state
    if not st:
        return False
    now = time.time()
    interval = st["interval"]
    frames = st["frames"]
    n = len(frames)
    if n <= 0:
        _stop_stream()
        return False
    if st["once"] and st["sent"] >= n:
        if now < st.get("next_at", 0):
            return False
        w, h = await bridge.panel_size()
        black = timers.frame_png("fired", color="000000", w=w, h=h, blink_on=False)
        ok = await _send_png_to_panel(black)
        _stop_stream()
        return ok
    if now < st.get("next_at", 0) - 0.005:
        return False
    idx = st["idx"] % n
    prev_next = st.get("next_at", now)
    ok = await _send_png_to_panel(frames[idx])
    st["idx"] = (idx + 1) % n
    st["sent"] = st.get("sent", 0) + 1
    after = time.time()
    nxt = prev_next + interval
    if nxt < after - 0.03:
        nxt = after + interval * 0.5
    st["next_at"] = nxt
    return ok


async def _stream_ticker() -> None:
    while True:
        try:
            await _push_stream()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.02)


async def _text_stream_from_bridge(effect: str, req: TextReq) -> dict | None:
    """Fetch sprite from bridge and start PNG streaming for speeds below 20."""
    try:
        r = await bridge.call_raw("POST", "/text/fx/preview", json={
            "text": req.text, "color": req.color, "effect": effect,
            "speed": req.speed, "rainbow": req.rainbow,
            "font_path": req.font_path, "font_size": req.font_size,
            "once": req.once,
        })
    except bridge.BridgeError:
        return None
    try:
        iv = int(r.headers.get("x-interval") or 20)
    except Exception:  # noqa: BLE001
        iv = 20
    if iv <= 20:
        return None
    try:
        n = int(r.headers.get("x-frames") or "1")
    except Exception:  # noqa: BLE001
        n = 1
    w, h = await bridge.panel_size()
    img = Image.open(io.BytesIO(r.content)).convert("RGB")
    n = max(1, min(n, img.width // w))
    frames: list[bytes] = []
    for i in range(n):
        fr = img.crop((i * w, 0, (i + 1) * w, h))
        buf = io.BytesIO()
        fr.save(buf, "PNG")
        frames.append(buf.getvalue())
    _stop_stream()
    await _start_stream(frames, iv, once=req.once)
    return {"ok": True, "effect": effect, "kind": "stream", "interval": iv, "frames": n}


async def _deliver_text(req: TextReq) -> dict:
    effect = req.effect or "auto"
    speed = max(0, min(100, int(req.speed)))
    # Resolve auto mode: short static text stays native; long text scrolls.
    resolved_effect = effect
    if effect == "auto":
        try:
            w, _ = await bridge.panel_size()
            pr = await bridge.call_raw("POST", "/text/preview", json={
                "text": req.text, "color": req.color, "rainbow": req.rainbow,
                "font_path": req.font_path, "font_size": req.font_size,
            })
            width = int(pr.headers.get("x-text-width") or 0)
            resolved_effect = "scroll_left" if width > w else "static"
        except bridge.BridgeError:
            resolved_effect = "static"
    elif effect in ("scroll_left", "scroll_right"):
        resolved_effect = effect

    _stop_stream()
    _stop_text_loop()
    if resolved_effect in FX_IDS:
        res = await bpost("/text/fx", {
            "text": req.text, "effect": resolved_effect, "color": req.color,
            "speed": speed, "rainbow": req.rainbow,
            "font_path": req.font_path, "font_size": req.font_size,
            "once": req.once,
        })
    else:
        payload = req.model_dump()
        payload["speed"] = speed
        if effect == "scroll_left" or resolved_effect == "scroll_left":
            payload["mode"] = 1
        elif effect == "scroll_right" or resolved_effect == "scroll_right":
            payload["mode"] = 2
        elif effect not in ("auto",):
            raise HTTPException(400, f"unknown effect {effect!r}")
        res = await bpost("/text", payload)
        if isinstance(res, dict):
            _start_text_loop(payload, res)
    return res


@app.post("/api/text")
async def show_text(req: TextReq):
    _modes_off()
    res = await _deliver_text(req)
    _save_panel_state({"kind": "text", "payload": req.model_dump()})
    if req.once and isinstance(res, dict) and res.get("kind") != "stream":
        cyc = res.get("cycle_s")
        if cyc is None and isinstance(res.get("result"), dict):
            cyc = res["result"].get("cycle_s")
        if cyc is not None:
            _schedule_once_stop(None, float(cyc))
        elif res.get("final_png_b64"):
            # fallback path (bridge older response)
            _schedule_once_stop(res["final_png_b64"], float(res.get("cycle_s", 1.0)))
        res = {k: v for k, v in res.items() if k != "final_png_b64"}
    elif req.once and isinstance(res, dict) and res.get("kind") == "stream":
        res = {k: v for k, v in res.items() if k != "final_png_b64"}
    return {"ok": True, "result": res}


@app.post("/api/image")
async def show_image(file: UploadFile = File(...), fit: str = Form("stretch")):
    _modes_off()
    if fit not in {"stretch", "contain", "cover"}:
        raise HTTPException(400, "fit: stretch | contain | cover")
    data = await file.read()
    if not data:
        raise HTTPException(400, "пустой файл")
    w, h = await bridge.panel_size()
    try:
        png = imaging.resize_image(data, w, h, fit)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"не удалось прочитать изображение: {e}")
    res = await bfile("/image", png, "image.png", {"fit": "stretch"})
    return {"ok": True, "result": res}


@app.post("/api/gif")
async def show_gif(file: UploadFile = File(...), speed: int = Form(25)):
    _modes_off()
    s = max(0, min(100, int(speed)))
    data = await file.read()
    if not data:
        raise HTTPException(400, "пустой файл")
    w, h = await bridge.panel_size()
    try:
        payload, kind, n_frames = imaging.prepare_gif_for_panel(data, w, h, s)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"не удалось прочитать GIF: {e}")
    if kind == "png":
        res = await bfile("/image", payload, "anim.png", {"fit": "stretch"})
    else:
        res = await bfile("/gif", payload, "anim.gif", {"speed": "600", "raw": "true"})
    return {"ok": True, "frames": n_frames, "kind": kind, "result": res}


@app.post("/api/gif/preview")
async def gif_preview(file: UploadFile = File(...), speed: int = Form(25)):
    data = await file.read()
    if not data:
        raise HTTPException(400, "пустой файл")
    w, h = await bridge.panel_size()
    s = max(0, min(100, int(speed)))
    try:
        sprite, frames, interval = imaging.gif_sprite_png(data, w, h, s)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"не удалось прочитать GIF: {e}")
    return Response(content=sprite, media_type="image/png",
                    headers={"X-Frames": str(frames), "X-Interval": str(interval),
                             "X-Width": str(w), "X-Height": str(h)})


CLOCK_FILE = DATA_DIR / "clock.json"
_clock_lock = asyncio.Lock()


def _load_clock() -> dict:
    try:
        st = json.loads(CLOCK_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"enabled": False}
    if isinstance(st, dict) and st.get("style") and st["style"] not in clocks.CLOCK_IDS:
        st["style"] = "minimal"
    return st if isinstance(st, dict) else {"enabled": False}


def _save_clock(st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CLOCK_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _clock_off() -> None:
    """Any other content command turns the clock mode off."""
    if _load_clock().get("enabled"):
        st = _load_clock()
        st["enabled"] = False
        _save_clock(st)


def _clock_key(style: str, now: datetime) -> str:
    """How often the frame changes: seconds for ticking styles, minute for the rest."""
    if style in ("seconds", "secondsbar", "blink"):
        return now.strftime("%H:%M:%S")
    if style == "daybar":
        return now.strftime("%H:%M:") + str(now.second // 10)
    return now.strftime("%H:%M")


async def _push_clock(force: bool = False) -> bool:
    """Push a fresh 64x16 frame when the clock reading has changed."""
    if _splash_active():
        return False
    st = _load_clock()
    if not st.get("enabled"):
        return False
    style = st.get("style", "minimal")
    now = _now_local()
    key = _clock_key(style, now)
    if not force and key == st.get("last_key"):
        return False
    async with _clock_lock:
        st = _load_clock()
        if not st.get("enabled"):
            return False
        style = st.get("style", "minimal")
        color = st.get("color", "00ff88")
        h24 = bool(st.get("h24", True))
        now = _now_local()
        key = _clock_key(style, now)
        if not force and key == st.get("last_key"):
            return False
        if time.time() - float(st.get("last_attempt", 0)) < 0.25 and not force:
            return False
        st["last_attempt"] = time.time()
        _save_clock(st)
        try:
            bst = await bridge.status()
        except bridge.BridgeError:
            return False
        if not bst.get("connected"):
            return False
        m = bst["model"]
        w, h = int(m["width"]), int(m["height"])
        try:
            png = clocks.frame_png(style, now, w, h, color, h24, _ui_lang())
        except Exception:  # noqa: BLE001
            return False
        try:
            await bridge.call("POST", "/image", files={"file": ("clock.png", png, "image/png")},
                              data={"fit": "stretch"})
        except bridge.BridgeError:
            return False
        # Do not overwrite a newer style/color/format or a mode switch made during the BLE upload.
        cur = _load_clock()
        if not cur.get("enabled"):
            return False
        if cur.get("style", "minimal") != style or cur.get("color", "00ff88") != color or bool(cur.get("h24", True)) != h24:
            return False
        cur["last_key"] = key
        cur["last_push"] = time.time()
        _save_clock(cur)
        return True


_event_cd_lead: float = 0.18
_event_last_yearly_sync: float = 0.0


async def _clock_ticker() -> None:
    last_slow = 0.0
    while True:
        now_ts = time.time()
        run_slow = (now_ts - last_slow) >= 0.25
        if run_slow:
            last_slow = now_ts
        if _panel_power_on():
            # Precision 1 Hz pushers run first on every boundary-snapped wake (~20 Hz max)
            # so seconds in Clock, Timer, and Events countdown never drift or stutter.
            try:
                await _push_clock()
            except Exception:  # noqa: BLE001
                pass
            try:
                await _push_timer()
            except Exception:  # noqa: BLE001
                pass
            try:
                await _push_events()
            except Exception:  # noqa: BLE001
                pass
            if not run_slow and _playlist_is_active_fast:
                try:
                    await _playlist_tick()
                except Exception:  # noqa: BLE001
                    pass
            if run_slow:
                try:
                    await _push_scene()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _push_weather()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _push_astro()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _push_eco()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _push_sensors()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _push_finance()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _playlist_tick()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await _check_reminders()
                except Exception:  # noqa: BLE001
                    pass
        if run_slow:
            global _event_last_yearly_sync
            if (now_ts - _event_last_yearly_sync) >= 30.0:
                _event_last_yearly_sync = now_ts
                try:
                    _sync_yearly_events_now()
                except Exception:  # noqa: BLE001
                    pass
            try:
                await _alarm_tick()
            except Exception:  # noqa: BLE001
                pass
            try:
                await _sleep_tick()
            except Exception:  # noqa: BLE001
                pass
        # Snap wake-up to both raw wall-clock second boundaries (.002s) and BLE-lead-compensated
        # countdown boundaries so 1 Hz frames never suffer phase-slip beat jitter.
        after_ts = time.time()
        d_raw = 1.002 - (after_ts % 1.0)
        d_lead = 1.002 - ((after_ts + _event_cd_lead) % 1.0)
        d_next = min(d_raw, d_lead)
        await asyncio.sleep(max(0.003, d_next) if d_next <= 0.085 else 0.05)


@app.on_event("startup")
async def _startup() -> None:
    try:
        extras.load_sleep()  # one-time migration of legacy night_* fields from alarms.json
    except Exception:  # noqa: BLE001
        pass
    try:
        _sync_yearly_events_now()
    except Exception:  # noqa: BLE001
        pass
    try:
        await _alarm_tick()
    except Exception:  # noqa: BLE001
        pass
    try:
        await _sleep_tick()
    except Exception:  # noqa: BLE001
        pass
    ha_mqtt.mqtt_bridge.app_version = APP_VERSION
    ha_mqtt.mqtt_bridge.on_command = _handle_mqtt_command
    ha_mqtt.mqtt_bridge.get_initial_state = _collect_mqtt_state
    asyncio.create_task(ha_mqtt.mqtt_bridge.restart())
    asyncio.create_task(_mqtt_telemetry_ticker())
    asyncio.create_task(_sync_lang_to_gateway(str(_load_settings().get("lang") or "en")))
    asyncio.create_task(_sync_alarms_to_gateway(force=True))
    asyncio.create_task(_sync_sleep_to_gateway(force=True))
    asyncio.create_task(_clock_ticker())
    asyncio.create_task(_preset_ticker())
    asyncio.create_task(_reconnect_ticker())


TIMER_FILE = DATA_DIR / "timer.json"
PANEL_STATE_FILE = DATA_DIR / "panel_state.json"
TIMER_BLINK_SECONDS = 5.0
TIMER_BLINK_STEP = 0.25
_timer_lock = asyncio.Lock()
_restore_task: asyncio.Task | None = None


def _cancel_restore_task() -> None:
    global _restore_task
    if _restore_task is not None and not _restore_task.done():
        _restore_task.cancel()
    _restore_task = None


def _start_restore_task(prev: dict | None) -> None:
    global _restore_task
    _cancel_restore_task()

    async def _runner() -> None:
        while True:
            try:
                if await _restore_previous_mode(prev):
                    return
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.5)

    _restore_task = asyncio.create_task(_runner())


def _load_timer() -> dict:
    try:
        return json.loads(TIMER_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"running": False, "paused": False, "fired": False}


def _save_timer(st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    TIMER_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _timer_off() -> None:
    st = _load_timer()
    if st.get("running") or st.get("paused") or st.get("fired"):
        _save_timer({"running": False, "paused": False, "fired": False, "duration": st.get("duration", 60),
                     "remaining": 0, "color": st.get("color", "ff453a"), "last_key": ""})


def _load_panel_state() -> dict | None:
    try:
        data = json.loads(PANEL_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _save_panel_state(state: dict | None) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if state is None:
        try:
            PANEL_STATE_FILE.unlink()
        except FileNotFoundError:
            pass
        return
    PANEL_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


async def _restore_previous_mode(prev: dict | None) -> bool:
    """Re-apply the content that was on the panel before the timer/preset was started."""
    try:
        if not prev or not isinstance(prev, dict):
            # No stored previous content: clear the panel to black
            w, h = await bridge.panel_size()
            png = timers.frame_png("fired", color="000000", w=w, h=h, blink_on=False)
            try:
                await _send_timer_frame(png)
            except Exception:  # noqa: BLE001
                pass
            _save_panel_state(None)
            return True
        kind = prev.get("kind")
        if kind == "preset":
            ok = await _preset_restore_snapshot(prev.get("preset"))
            return bool(ok)
        if kind == "weather":
            try:
                wst = weather.load_state()
                wst["active"] = True
                wst["last_key"] = ""
                wst["last_attempt"] = 0
                weather.save_state(wst)
                ok = await _push_weather(force=True)
                if ok:
                    _save_panel_state({"kind": "weather"})
                return ok
            except Exception:  # noqa: BLE001
                return False
        if kind == "astro":
            try:
                ast = astro.load_state()
                ast["active"] = True
                ast["last_key"] = ""
                ast["last_attempt"] = 0
                astro.save_state(ast)
                ok = await _push_astro(force=True)
                if ok:
                    _save_panel_state({"kind": "astro"})
                return ok
            except Exception:  # noqa: BLE001
                return False
        if kind == "eco":
            try:
                ec = eco.load_state()
                ec["active"] = True
                ec["last_key"] = ""
                ec["last_attempt"] = 0
                eco.save_state(ec)
                ok = await _push_eco(force=True)
                if ok:
                    _save_panel_state({"kind": "eco"})
                return ok
            except Exception:  # noqa: BLE001
                return False
        if kind == "sensors":
            try:
                sst = ha_mqtt.load_sensors()
                sst["active"] = True
                sst["last_key"] = ""
                sst["last_attempt"] = 0
                ha_mqtt.save_sensors(sst)
                ok = await _push_sensors(force=True)
                if ok:
                    _save_panel_state({"kind": "sensors"})
                return ok
            except Exception:  # noqa: BLE001
                return False
        if kind == "events":
            try:
                est = _sync_yearly_events_now()
                if not extras.enabled_events(est.get("items") or []):
                    est["active"] = False
                    extras.save_events(est)
                    _save_panel_state(None)
                    await _clear_panel_black()
                    return True
                est["active"] = True
                est["last_key"] = ""
                est["last_attempt"] = 0
                est["shown_at"] = 0.0
                extras.save_events(est)
                ok = await _push_events(force=True)
                _save_panel_state({"kind": "events"})
                return bool(ok) or True
            except Exception:  # noqa: BLE001
                return False
        if kind == "clock":
            style = prev.get("style", "minimal")
            if style not in clocks.CLOCK_IDS:
                style = "minimal"
            _save_clock({"enabled": True, "style": style,
                         "color": prev.get("color", "00ff88"),
                         "h24": bool(prev.get("h24", True)),
                         "last_push": 0, "last_key": "", "last_attempt": 0})
            ok = await _push_clock(force=True)
            if ok:
                _save_panel_state(prev)
            return ok
        if kind == "scene":
            try:
                sp = int(_load_settings().get("speed", 25))
                await _send_scene(prev.get("id", "matrix"), sp, 1)
                prev = dict(prev)
                prev["speed"] = sp
                _save_panel_state(prev)
                return True
            except HTTPException:
                return False
        if kind == "text":
            try:
                p2 = dict(prev.get("payload", {}))
                p2["speed"] = int(_load_settings().get("speed", 25))
                req = TextReq(**p2)
                await _deliver_text(req)
                prev = dict(prev)
                prev["payload"] = p2
                _save_panel_state(prev)
                return True
            except Exception:  # noqa: BLE001
                return False
        if kind == "pixels":
            try:
                w, h = await bridge.panel_size()
                png = imaging.pixels_to_png(prev.get("pixels", {}), w, h)
                await bfile("/image", png, "pixels.png", {"fit": "stretch"})
                _save_panel_state(prev)
                return True
            except Exception:  # noqa: BLE001
                return False
    except Exception:  # noqa: BLE001
        return False
    return True


SCENE_FILE = DATA_DIR / "scene.json"


def _load_scene() -> dict:
    try:
        return json.loads(SCENE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"active": False}


def _save_scene(st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SCENE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _scene_off() -> None:
    st = _load_scene()
    if st.get("active"):
        st["active"] = False
        _save_scene(st)


def _modes_off() -> None:
    """Any content command turns the server-driven clock/timer/scene/once/stream modes off."""
    _cancel_connect_splash()
    _cancel_once_task()
    _cancel_restore_task()
    _stop_stream()
    _stop_text_loop()
    _clock_off()
    _weather_off()
    _astro_off()
    _eco_off()
    _sensors_off()
    _events_off()
    _finance_off()
    _playlist_off()
    _timer_off()
    _preset_off()
    _scene_off()


def _timer_status(st: dict | None = None) -> dict:
    st = st or _load_timer()
    now = time.time()
    running = bool(st.get("running"))
    paused = bool(st.get("paused"))
    fired = bool(st.get("fired"))
    duration = int(st.get("duration", 0) or 0)
    if running:
        remaining = max(0, int(math.ceil(float(st.get("ends_at", now)) - now)))
    else:
        remaining = int(st.get("remaining", 0) or 0)
    fired_left = 0.0
    if fired:
        fired_left = max(0.0, TIMER_BLINK_SECONDS - (now - float(st.get("fired_at", now))))
    return {"running": running, "paused": paused, "fired": fired,
            "fired_left": round(fired_left, 1),
            "remaining": remaining, "duration": duration, "color": st.get("color", "ff453a"),
            "then_clock": bool(st.get("then_clock", False)),
            "clock_color": st.get("clock_color", "00ff88"),
            "clock_style": st.get("clock_style", "minimal")}


async def _send_timer_frame(png: bytes) -> bool:
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    try:
        await bridge.call("POST", "/image", files={"file": ("timer.png", png, "image/png")},
                          data={"fit": "stretch"})
    except bridge.BridgeError:
        return False
    return True


async def _push_timer() -> bool:
    if _splash_active():
        return False
    st = _load_timer()
    if not (st.get("running") or st.get("fired")):
        return False
    now = time.time()
    fired = bool(st.get("fired"))
    if st.get("running") and not fired:
        remaining = max(0, int(math.ceil(float(st.get("ends_at", now)) - now)))
        if remaining <= 0:
            # The timer finishes with a 5-second blinking signal, then the panel
            # returns to whatever mode was active before the timer.
            async with _timer_lock:
                st = _load_timer()
                st["running"] = False
                st["paused"] = False
                st["fired"] = True
                st["fired_at"] = now
                st["remaining"] = 0
                st["last_key"] = ""
                _save_timer(st)
            fired = True
            st = _load_timer()
    if fired:
        fired_at = float(st.get("fired_at", now))
        if now - fired_at >= TIMER_BLINK_SECONDS:
            # 5 seconds elapsed: stop blinking immediately, clear timer state and
            # restore the previous panel mode in the background (BLE upload takes ~1s).
            async with _timer_lock:
                st = _load_timer()
                resume = st.get("resume")
                _save_timer({"running": False, "paused": False, "fired": False,
                             "duration": st.get("duration", 60), "remaining": 0,
                             "color": st.get("color", "ff453a"),
                             "last_key": "", "last_attempt": 0})
            _start_restore_task(resume)
            return True
        phase = int((now - fired_at) / TIMER_BLINK_STEP) % 2
        blink_on = phase == 0
        key = "fired:1" if blink_on else "fired:0"
        if key == st.get("last_key"):
            return False
        if time.time() - float(st.get("last_attempt", 0)) < 0.12:
            return False
        st["last_attempt"] = time.time()
        _save_timer(st)
        w, h = await bridge.panel_size()
        png = timers.frame_png("fired", color=st.get("color", "ff453a"), w=w, h=h, blink_on=blink_on)
        if await _send_timer_frame(png):
            st = _load_timer()
            st["last_key"] = key
            _save_timer(st)
            return True
        return False
    if st.get("running"):
        remaining = max(0, int(math.ceil(float(st.get("ends_at", now)) - now)))
        key = f"run:{remaining}"
        if key == st.get("last_key"):
            return False
        if time.time() - float(st.get("last_attempt", 0)) < 0.2:
            return False
        st["last_attempt"] = time.time()
        _save_timer(st)
        w, h = await bridge.panel_size()
        png = timers.frame_png("running", remaining=remaining, duration=int(st.get("duration", 1)),
                               color=st.get("color", "ff453a"), w=w, h=h)
        if await _send_timer_frame(png):
            st = _load_timer()
            st["last_key"] = key
            _save_timer(st)
            return True
    return False


class TimerReq(BaseModel):
    seconds: int = Field(ge=1, le=86400)
    color: str = "ff453a"
    then_clock: bool = False
    clock_style: str = "minimal"
    clock_color: str = "00ff88"


@app.get("/api/timer")
async def timer_status():
    return _timer_status()


@app.get("/api/timer/preview")
async def timer_preview(seconds: int = 300, duration: int = 300, color: str = "ff453a",
                        kind: str = "running", blink: int = 1):
    w, h = await bridge.panel_size()
    png = timers.frame_png(kind, remaining=seconds, duration=max(1, duration), color=color,
                           w=w, h=h, blink_on=bool(blink))
    return Response(content=png, media_type="image/png")


@app.post("/api/timer")
async def timer_start(req: TimerReq):
    _cancel_restore_task()
    old = _load_timer()
    resume = old.get("resume") if (old.get("running") or old.get("paused") or old.get("fired")) else None
    if resume is None:
        resume = _load_panel_state()
    if resume is None:
        clk = _load_clock()
        if clk.get("enabled"):
            resume = {"kind": "clock", "style": clk.get("style", "minimal"),
                      "color": clk.get("color", "00ff88"), "h24": bool(clk.get("h24", True))}
        else:
            sc = _load_scene()
            if sc.get("active"):
                resume = {"kind": "scene", "id": sc.get("id", "matrix"),
                          "speed": int(sc.get("speed", 60))}
    _stop_stream()
    _clock_off()
    _weather_off()
    _astro_off()
    _eco_off()
    _sensors_off()
    _events_off()
    _finance_off()
    _playlist_off()
    _scene_off()
    _preset_off()
    now = time.time()
    _save_timer({"running": True, "paused": False, "fired": False, "fired_at": 0,
                 "ends_at": now + req.seconds, "duration": req.seconds, "remaining": req.seconds,
                 "color": req.color, "last_key": "", "last_attempt": 0,
                 "then_clock": req.then_clock, "clock_style": req.clock_style,
                 "clock_color": req.clock_color, "resume": resume})
    pushed = await _push_timer()
    return {"ok": True, "pushed": pushed, "status": _timer_status()}


@app.post("/api/timer/pause")
async def timer_pause():
    st = _load_timer()
    if st.get("running"):
        st["remaining"] = max(0, int(math.ceil(float(st.get("ends_at", time.time())) - time.time())))
        st["running"] = False
        st["paused"] = True
        _save_timer(st)
    return {"ok": True, "status": _timer_status()}


@app.post("/api/timer/resume")
async def timer_resume():
    st = _load_timer()
    if st.get("paused"):
        st["running"] = True
        st["paused"] = False
        st["fired"] = False
        st["ends_at"] = time.time() + max(1, int(st.get("remaining", 1)))
        st["last_key"] = ""
        _save_timer(st)
        await _push_timer()
    return {"ok": True, "status": _timer_status()}


@app.post("/api/timer/stop")
async def timer_stop():
    st = _load_timer()
    was_active = bool(st.get("running") or st.get("paused") or st.get("fired"))
    resume = st.get("resume")
    _timer_off()
    restored = False
    if was_active and resume:
        restored = await _restore_previous_mode(resume)
    return {"ok": True, "restored": restored}


@app.get("/api/clocks")
async def clock_styles():
    return clocks.CLOCKS


@app.get("/api/clocks/{style_id}/preview")
async def clock_preview(style_id: str, color: str = "00ff88", h24: bool = True, lang: Optional[str] = None):
    if style_id not in clocks.CLOCK_IDS:
        raise HTTPException(404, "unknown clock style")
    w, h = await bridge.panel_size()
    return Response(clocks.frame_png(style_id, _now_local(), w, h, color, h24, _ui_lang(lang)), media_type="image/png")


@app.get("/api/clock/status")
async def clock_status():
    return _load_clock()


@app.post("/api/clock")
async def show_clock(req: ClockReq):
    _stop_stream()
    _timer_off()
    _preset_off()
    _weather_off()
    _astro_off()
    _eco_off()
    _sensors_off()
    _events_off()
    _finance_off()
    _playlist_off()
    _scene_off()
    style = req.style
    if isinstance(style, int):
        style = clocks.CLOCK_IDS[style % len(clocks.CLOCK_IDS)]
    if style not in clocks.CLOCK_IDS:
        raise HTTPException(404, "unknown clock style")
    _save_clock({"enabled": True, "style": style, "color": req.color,
                 "h24": req.h24, "last_push": 0, "last_key": "", "last_attempt": 0})
    _save_panel_state({"kind": "clock", "style": style, "color": req.color, "h24": req.h24})
    pushed = await _push_clock(force=True)
    return {"ok": True, "pushed": pushed, "pending": not pushed}


class ClockPrefsReq(BaseModel):
    style: Optional[Union[str, int]] = None
    color: Optional[str] = None
    h24: Optional[bool] = None


@app.put("/api/clock/prefs")
async def save_clock_prefs(req: ClockPrefsReq):
    """Persist style/colour/24h from the Clock tab even when clocks are not running yet.

    Playlist clock steps read these saved preferences; if clocks are currently on the panel,
    the new frame is pushed immediately.
    """
    async with _clock_lock:
        st = _load_clock()
        if req.style is not None:
            style = req.style
            if isinstance(style, int):
                style = clocks.CLOCK_IDS[style % len(clocks.CLOCK_IDS)]
            if style in clocks.CLOCK_IDS:
                st["style"] = style
        if req.color is not None:
            c = str(req.color).strip().lstrip("#")[:6]
            if len(c) == 6:
                try:
                    int(c, 16)
                    st["color"] = c
                except ValueError:
                    pass
        if req.h24 is not None:
            st["h24"] = bool(req.h24)
        st["last_key"] = ""
        st["last_attempt"] = 0
        _save_clock(st)
        ps = _load_panel_state()
        if isinstance(ps, dict) and ps.get("kind") == "clock":
            _save_panel_state({**ps, "style": st.get("style", "minimal"),
                               "color": st.get("color", "00ff88"), "h24": bool(st.get("h24", True))})
    pushed = False
    if st.get("enabled"):
        pushed = await _push_clock(force=True)
    return {"ok": True, "style": st.get("style", "minimal"), "color": st.get("color", "00ff88"),
            "h24": bool(st.get("h24", True)), "enabled": bool(st.get("enabled")), "pushed": bool(pushed)}


@app.post("/api/clock/stop")
async def stop_clock():
    _modes_off()
    _save_panel_state(None)
    return {"ok": True}


@app.get("/api/scenes")
async def scenes():
    return presets.SCENES


@app.get("/api/scenes/{scene_id}/preview")
async def scene_preview(scene_id: str, speed: int = 25):
    if scene_id not in presets.PRESET_IDS:
        raise HTTPException(404, "unknown scene")
    w, h = await bridge.panel_size()
    data, ext = presets.build(scene_id, w, h, max(0, min(100, speed)), 1)
    return Response(content=data, media_type="image/gif" if ext == "gif" else "image/png",
                    headers={"Cache-Control": "no-cache"})


@app.get("/api/scenes/{scene_id}/sprite")
async def scene_sprite(scene_id: str, speed: int = 25):
    if scene_id not in presets.PRESET_IDS:
        raise HTTPException(404, "unknown scene")
    w, h = await bridge.panel_size()
    png, n, interval = presets.scene_sprite(scene_id, w, h, max(0, min(100, speed)))
    return Response(content=png, media_type="image/png",
                    headers={"X-Frames": str(n), "X-Interval": str(interval),
                             "Cache-Control": "no-cache"})


async def _send_scene(scene_id: str, speed: int = 25, seed: int = 1) -> dict:
    if scene_id not in presets.PRESET_IDS:
        raise HTTPException(404, "unknown scene")
    w, h = await bridge.panel_size()
    out = presets.build_scene(scene_id, w, h, speed, seed)
    if out.get("stream"):
        # Legacy fallback: no built-in scene sets stream=True anymore.
        frames, iv, n = presets.scene_stream_pngs(scene_id, w, h, speed, seed)
        _stop_stream()
        await _start_stream(frames, iv, once=False)
        return {"frame_ms": iv, "frames": n, "dynamic": out["dynamic"],
                "cycle_s": round(n * iv / 1000.0, 2), "stream": True}
    _stop_stream()
    if out["ext"] == "png":
        await bfile("/image", out["data"], "scene.png", {"fit": "stretch"})
    else:
        await bfile("/gif", out["data"], "scene.gif", {"speed": "600", "raw": "true"})
    return {"frame_ms": out["frame_ms"], "frames": out["frames"], "dynamic": out["dynamic"],
            "cycle_s": out["cycle_s"], "stream": False}


async def _push_scene() -> bool:
    """Re-randomise live scenes (stars, fire, matrix, snow, meteor, fireflies) each cycle."""
    if _splash_active():
        return False
    st = _load_scene()
    if not st.get("active") or not st.get("dynamic"):
        return False
    if time.time() < float(st.get("next_at", 0)):
        return False
    if time.time() - float(st.get("last_attempt", 0)) < 0.5:
        return False
    st["last_attempt"] = time.time()
    _save_scene(st)
    scene_id = st["id"]
    speed = int(st.get("speed", 25))
    seed = random.randrange(1, 1 << 30)
    try:
        info = await _send_scene(scene_id, speed, seed)
    except HTTPException:
        return False
    st = _load_scene()
    if not st.get("active") or st.get("id") != scene_id:
        return False
    st["seed"] = seed
    st["next_at"] = time.time() + max(1.0, float(info["cycle_s"])) - 0.15
    _save_scene(st)
    return True


@app.post("/api/scene")
async def show_scene(req: SceneReq):
    _modes_off()
    seed = random.randrange(1, 1 << 30) if req.id in presets.DYNAMIC else 1
    info = await _send_scene(req.id, req.speed, seed)
    if info["dynamic"]:
        _save_scene({"active": True, "id": req.id, "speed": req.speed, "seed": seed,
                     "dynamic": True, "next_at": time.time() + max(1.0, float(info["cycle_s"])) - 0.15,
                     "last_attempt": 0})
    _save_panel_state({"kind": "scene", "id": req.id, "speed": req.speed})
    return {"ok": True, "result": info}


class PixelArtSaveReq(BaseModel):
    id: Optional[str] = None
    name: str = ""
    pixels: dict[str, str] = Field(default_factory=dict)


@app.post("/api/pixels")
async def show_pixels(req: PixelsReq):
    _modes_off()
    w, h = await bridge.panel_size()
    png = imaging.pixels_to_png(req.pixels, w, h)
    res = await bfile("/image", png, "pixels.png", {"fit": "stretch"})
    _save_panel_state({"kind": "pixels", "pixels": req.pixels})
    return {"ok": True, "result": res}


@app.get("/api/pixels/gallery")
async def pixels_gallery_get():
    return extras.load_pixel_gallery()


@app.post("/api/pixels/gallery")
async def pixels_gallery_save(req: PixelArtSaveReq):
    px = extras._clean_pixels_map(req.pixels)
    if not px:
        raise HTTPException(400, "рисунок пуст — закрасьте хотя бы один пиксель")
    gal = extras.load_pixel_gallery()
    items = gal.get("items") or []
    nm = str(req.name or "").strip()[:36]
    now = time.time()
    target = None
    if req.id:
        target = next((it for it in items if it.get("id") == req.id), None)
    if target is not None and (not nm or nm == target.get("name")):
        target["pixels"] = px
        target["count"] = len(px)
        target["updated_at"] = now
        if nm:
            target["name"] = nm
        saved = target
    else:
        if not nm:
            nm = f"Рисунок {len(items) + 1}"
        art_id = f"px_{int(now * 1000)}"
        saved = {"id": art_id, "name": nm, "pixels": px, "count": len(px), "updated_at": now}
        items.append(saved)
    extras.save_pixel_gallery({"items": items})
    return {"ok": True, "item": saved, "items": extras.load_pixel_gallery()["items"]}


@app.delete("/api/pixels/gallery/{art_id}")
async def pixels_gallery_delete(art_id: str):
    gal = extras.load_pixel_gallery()
    items = [it for it in (gal.get("items") or []) if it.get("id") != art_id]
    extras.save_pixel_gallery({"items": items})
    return {"ok": True, "items": items}


@app.get("/api/pixels/gallery/{art_id}/preview")
async def pixels_gallery_preview(art_id: str):
    gal = extras.load_pixel_gallery()
    art = next((it for it in (gal.get("items") or []) if it.get("id") == art_id), None)
    if not art:
        raise HTTPException(404, "drawing not found")
    png = imaging.pixels_to_png(art.get("pixels") or {}, 64, 16)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-cache"})


# --------------------------------------------------------------------------- settings


class SettingsReq(BaseModel):
    tz: str


@app.get("/api/settings")
async def get_settings():
    st = _load_settings()
    zones = []
    seen = set()
    for z in POPULAR_TZ:
        if z in _ALL_TIMEZONES and z not in seen:
            zones.append({"id": z, "label": z, "offset": _tz_offset_label(z), "popular": True})
            seen.add(z)
    for z in _ALL_TIMEZONES_SORTED:
        if z not in seen:
            zones.append({"id": z, "label": z, "offset": _tz_offset_label(z), "popular": False})
            seen.add(z)
    return {"tz": st["tz"], "zones": zones, "now": _now_local().strftime("%H:%M:%S"),
            "date": _now_local().strftime("%d.%m.%Y"),
            "brightness": int(st.get("brightness", 80)), "power": bool(st.get("power", True)),
            "speed": int(st.get("speed", 25)), "flip": bool(st.get("flip", False)),
            "lang": str(st.get("lang") or "en")}


async def _sync_lang_to_gateway(lang: str) -> bool:
    val = extras.normalize_lang(lang)
    try:
        res = await bridge.call("POST", "/gateway/lang", json={"lang": val})
        return bool(isinstance(res, dict) and res.get("ok"))
    except Exception:  # noqa: BLE001
        return False


class LangReq(BaseModel):
    lang: str


@app.post("/api/lang")
async def set_lang(req: LangReq):
    val = extras.normalize_lang(req.lang)
    prev = _ui_lang()
    st = _load_settings()
    st["lang"] = val
    _save_settings(st)
    if prev != val:
        # The Events prefetch cache is language-keyed; drop any in-flight/old-language
        # media so the very next prefetch/switch renders the newly selected language.
        _reset_event_prefetch_cache()
    asyncio.create_task(_sync_lang_to_gateway(val))
    return {"ok": True, "lang": val}


@app.put("/api/settings")
async def put_settings(req: SettingsReq):
    if req.tz not in available_timezones():
        raise HTTPException(400, f"unknown timezone {req.tz!r}")
    st = _load_settings()
    st["tz"] = req.tz
    _save_settings(st)
    asyncio.create_task(_sync_alarms_to_gateway(force=True))
    asyncio.create_task(_sync_sleep_to_gateway(force=True))
    # sync the panel RTC as well (best effort: panel may be disconnected)
    synced = False
    try:
        await bpost("/time", {"tz_name": req.tz})
        synced = True
    except HTTPException:
        pass
    # if the server clock is running, force a fresh frame in the new timezone
    clk = _load_clock()
    if clk.get("enabled"):
        clk["last_key"] = ""
        _save_clock(clk)
        try:
            await _push_clock(force=True)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "tz": req.tz, "synced": synced, "now": _now_local().strftime("%H:%M:%S")}


# --------------------------------------------------------------------------- status presets

PRESET_CONFIG_FILE = DATA_DIR / "presets.json"
PRESET_STATE_FILE = DATA_DIR / "preset_state.json"
_preset_state: dict | None = None
_preset_lock = asyncio.Lock()


def _preset_merge_config(raw: dict | None) -> dict:
    cfg = {k: dict(v) for k, v in spresets.DEFAULT_CONFIG.items()}
    shared_font = None
    if isinstance(raw, dict):
        if raw.get("_font") in kfonts.FONT_IDS:
            shared_font = raw["_font"]
        for pid in cfg:
            src = raw.get(pid)
            if not isinstance(src, dict):
                continue
            allowed = spresets.PRESET_ANIMS.get(pid, spresets.ANIM_IDS)
            if src.get("animation") in allowed:
                cfg[pid]["animation"] = src["animation"]
            if src.get("font") in kfonts.FONT_IDS:
                cfg[pid]["font"] = src["font"]
                if shared_font is None:
                    shared_font = src["font"]
            if pid == "busy_timer":
                if src.get("duration_min") is not None:
                    try:
                        cfg[pid]["duration_min"] = max(1, min(1440, int(src["duration_min"])))
                    except Exception:  # noqa: BLE001
                        pass
                if src.get("on_finish") in spresets.FINISH_IDS:
                    cfg[pid]["on_finish"] = src["on_finish"]
                txt = str(src.get("text") or "").strip()
                if spresets.text_fits(txt, font=cfg[pid]["font"]):
                    cfg[pid]["text"] = txt
    eff_font = shared_font or kfonts.DEFAULT_FONT
    for pid, vals in cfg.items():
        allowed = spresets.PRESET_ANIMS.get(pid, spresets.ANIM_IDS)
        if vals.get("animation") not in allowed:
            vals["animation"] = spresets.DEFAULT_CONFIG[pid]["animation"]
        vals["font"] = kfonts.normalize_font(vals.get("font") or eff_font)
    bt_txt = str(cfg.get("busy_timer", {}).get("text") or "").strip()
    if not spresets.text_fits(bt_txt, font=cfg["busy_timer"]["font"]):
        cfg["busy_timer"]["text"] = spresets.POMODORO_TEXT_DEFAULT
    else:
        cfg["busy_timer"]["text"] = bt_txt
    return cfg


def _load_preset_config() -> dict:
    try:
        raw = json.loads(PRESET_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = None
    cfg = _preset_merge_config(raw)
    spd = int(_load_settings().get("speed", 25))
    for vals in cfg.values():
        vals["speed"] = spd
    return cfg


def _save_preset_config(cfg: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PRESET_CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def _pstate() -> dict:
    global _preset_state
    if _preset_state is None:
        try:
            raw = json.loads(PRESET_STATE_FILE.read_text(encoding="utf-8"))
            _preset_state = raw if isinstance(raw, dict) else {"active": False}
        except Exception:  # noqa: BLE001
            _preset_state = {"active": False}
        if _preset_state.get("id") not in spresets.DEF_BY_ID:
            _preset_state = {"active": False}
    return _preset_state


def _save_pstate(st: dict) -> None:
    global _preset_state
    _preset_state = st
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PRESET_STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _preset_off() -> None:
    st = _pstate()
    if st.get("active"):
        _save_pstate({"active": False})


def _preset_snapshot(st: dict) -> dict:
    keys = ("id", "animation", "speed", "font", "text", "started_at", "duration", "total", "ends_at",
            "on_finish", "resume", "fired", "fired_at")
    return {k: st.get(k) for k in keys}


def _preset_sync_panel_state(st: dict) -> None:
    _save_panel_state({"kind": "preset", "preset": _preset_snapshot(st)})


def _panel_resume_snapshot() -> dict | None:
    ps = _load_panel_state()
    if ps:
        return ps
    clk = _load_clock()
    if clk.get("enabled"):
        return {"kind": "clock", "style": clk.get("style", "minimal"),
                "color": clk.get("color", "00ff88"), "h24": bool(clk.get("h24", True))}
    sc = _load_scene()
    if sc.get("active"):
        return {"kind": "scene", "id": sc.get("id", "matrix"), "speed": int(sc.get("speed", 60))}
    return None


def _preset_color(pid: str) -> str:
    return spresets.DEF_BY_ID[pid]["color"]


def _preset_text(pid: str, lang: Optional[str] = None) -> str:
    return spresets.preset_text(pid, lang or _ui_lang())


async def _preset_push_persistent(st: dict) -> bool:
    pid = st["id"]
    try:
        pfont = kfonts.normalize_font(st.get("font") or _load_preset_config().get(pid, {}).get("font"))
        anim = st.get("animation", "static")
        spd = int(st.get("speed", 0))
        if anim == "static" or spd <= 0:
            png = extras._encode_png(
                spresets.render_status_frame(_preset_text(pid), _preset_color(pid), "static", 0, 0.0, font=pfont)
            )
            await bfile("/image", png, "preset.png", {"fit": "stretch"})
        else:
            data = spresets.build_status_gif(
                _preset_text(pid), _preset_color(pid), anim, spd, font=pfont,
            )
            await bfile("/gif", data, "preset.gif", {"speed": "600", "raw": "true"})
        st["last_push"] = time.time()
        st["last_conn_check"] = st["last_push"]
        st["was_connected"] = True
        _save_pstate(st)
        return True
    except Exception:  # noqa: BLE001
        st["last_push"] = 0
        _save_pstate(st)
        return False


async def _preset_apply_persistent(pid: str, cfg: dict, resume: dict | None) -> bool:
    now = time.time()
    st = {
        "active": True, "id": pid,
        "animation": cfg.get("animation", "static"),
        "speed": int(cfg.get("speed", 0)),
        "font": kfonts.normalize_font(cfg.get("font")),
        "started_at": now, "resume": resume,
        # sentinel: ticker leaves the state alone while the start request uploads the first frame
        "last_push": -1, "last_conn_check": now, "was_connected": True,
    }
    _save_pstate(st)
    _preset_sync_panel_state(st)
    return await _preset_push_persistent(st)


async def _preset_push_timed_block(st: dict, target_start: float) -> float:
    """Build and upload a 1-second block for target display time; returns upload duration."""
    remaining = max(1, int(math.ceil(float(st["ends_at"]) - target_start)))
    elapsed = max(0.0, target_start - float(st["started_at"]))
    pfont = kfonts.normalize_font(st.get("font") or _load_preset_config().get("busy_timer", {}).get("font"))
    data, _n, _iv = spresets.build_timed_block(
        remaining, int(st["total"]), _preset_color("busy_timer"),
        st.get("animation", "static"), int(st.get("speed", 0)), elapsed,
        text=st.get("text") or spresets.preset_text("busy_timer", _ui_lang()),
        font=pfont,
    )
    t0 = time.time()
    await bfile("/gif", data, "preset.gif", {"speed": "600", "raw": "true"})
    return time.time() - t0


async def _preset_timed_finish(st: dict) -> None:
    mode = st.get("on_finish", "free")
    resume = st.get("resume")
    _save_pstate({"active": False})
    if mode == "free":
        cfg = _load_preset_config()["free"]
        await _preset_apply_persistent("free", cfg, resume)
    elif mode == "prev":
        await _restore_previous_mode(resume)
    else:
        await _restore_previous_mode(None)


async def _preset_step_timed(st: dict) -> None:
    """Advance the timed preset: upload next 1s block, blink 00:00 after expiry, then finish."""
    now = time.time()
    if st.get("fired"):
        fired_at = float(st.get("fired_at") or now)
        if now - fired_at >= TIMER_BLINK_SECONDS:
            await _preset_timed_finish(st)
            return
        if now - float(st.get("last_attempt", 0)) < 0.12:
            return
        blink_on = int((now - fired_at) / TIMER_BLINK_STEP) % 2 == 0
        key = "fired:1" if blink_on else "fired:0"
        if key == st.get("last_key"):
            return
        st["last_attempt"] = now
        w, h = 64, 16
        try:
            bst = await bridge.status()
            if bst.get("connected") and bst.get("model"):
                w, h = int(bst["model"]["width"]), int(bst["model"]["height"])
        except bridge.BridgeError:
            pass
        png = spresets.fired_png(_preset_color("busy_timer"), blink_on, w, h)
        try:
            await bfile("/image", png, "preset_fired.png", {"fit": "stretch"})
            st["last_key"] = key
        except Exception:  # noqa: BLE001
            pass
        _save_pstate(st)
        return

    ends_at = float(st.get("ends_at") or 0)
    if not ends_at:
        await _preset_timed_finish(st)
        return
    if now >= ends_at and float(st.get("next_push_at", 0)) <= now:
        # The last block has played; switch to blinking 00:00.
        st["fired"] = True
        st["fired_at"] = now
        st["last_key"] = ""
        st["last_attempt"] = 0
        _save_pstate(st)
        return
    if now < float(st.get("next_push_at", 0)):
        return
    target = float(st.get("next_block_start") or st.get("started_at") or now)
    # After a container restart/reconnect do not fast-forward stale 1-second blocks:
    # realign the next block to "now" and count down from the true remaining time.
    if target < now - 0.75:
        target = now
        st["next_block_start"] = now
    if target >= ends_at:
        st["fired"] = True
        st["fired_at"] = now
        st["last_key"] = ""
        st["last_attempt"] = 0
        _save_pstate(st)
        return
    try:
        dur = await _preset_push_timed_block(st, target)
    except Exception:  # noqa: BLE001
        st["next_push_at"] = now + 0.35
        _save_pstate(st)
        return
    now2 = time.time()
    st["last_push"] = now2
    st["last_block_start"] = target
    st["next_block_start"] = target + 1.0
    lead = max(0.25, min(0.75, dur + 0.02))
    st["next_push_at"] = max(now2 + 0.05, target + 1.0 - lead)
    st["last_conn_check"] = now2
    st["was_connected"] = True
    _save_pstate(st)


async def _preset_tick() -> None:
    async with _preset_lock:
        if _splash_active():
            return
        st = _pstate()
        if not st.get("active"):
            return
        if st.get("id") == "busy_timer":
            await _preset_step_timed(st)
            return
        # Persistent preset: retry/push again after reconnect or a failed first upload.
        now = time.time()
        if now - float(st.get("last_conn_check", 0)) < 2.0 and st.get("last_push"):
            return
        try:
            bst = await bridge.status()
            conn = bool(bst.get("connected"))
        except bridge.BridgeError:
            conn = False
        st["last_conn_check"] = now
        if not conn:
            st["was_connected"] = False
            st["last_push"] = 0
            _save_pstate(st)
            return
        if not st.get("last_push") or not st.get("was_connected"):
            await _preset_push_persistent(st)
        st["was_connected"] = True
        _save_pstate(st)


async def _preset_ticker() -> None:
    while True:
        try:
            await _preset_tick()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.05)


async def _preset_restore_snapshot(snap: dict | None) -> bool:
    """Called when the timer returns to a preset that was on the panel before it."""
    if not isinstance(snap, dict) or snap.get("id") not in spresets.DEF_BY_ID:
        return False
    pid = snap["id"]
    resume = snap.get("resume")
    pfont = kfonts.normalize_font(snap.get("font") or _load_preset_config().get(pid, {}).get("font"))
    cfg = {
        "animation": snap.get("animation", "slide"),
        "speed": int(_load_settings().get("speed", 25)),
        "font": pfont,
        "on_finish": snap.get("on_finish", "free"),
        "text": snap.get("text") if spresets.text_fits(snap.get("text") or "", font=pfont) else spresets.POMODORO_TEXT_DEFAULT,
    }
    if pid != "busy_timer":
        return await _preset_apply_persistent(pid, cfg, resume)
    ends_at = float(snap.get("ends_at") or 0)
    now = time.time()
    if ends_at and now < ends_at and not snap.get("fired"):
        total = max(1, int(snap.get("total") or int(round(ends_at - float(snap.get("started_at", now))))))
        st = dict(snap)
        st.update({"active": True, "total": total, "next_block_start": now, "next_push_at": now,
                   "speed": int(_load_settings().get("speed", 25)),
                   "font": pfont,
                   "text": snap.get("text") if spresets.text_fits(snap.get("text") or "", font=pfont) else spresets.POMODORO_TEXT_DEFAULT,
                   "last_push": 0, "last_attempt": 0, "last_key": "", "fired": False, "fired_at": 0})
        _save_pstate(st)
        _preset_sync_panel_state(st)
        await _preset_tick()
        return True
    mode = snap.get("on_finish", "free")
    if mode == "free":
        return await _preset_apply_persistent("free", _load_preset_config()["free"], resume)
    if mode == "prev":
        return await _restore_previous_mode(resume)
    await _restore_previous_mode(None)
    return True


def _preset_status() -> dict:
    st = _pstate()
    if not st.get("active"):
        return {"active": False}
    out = {
        "active": True, "id": st["id"],
        "animation": st.get("animation", "static"),
        "speed": int(st.get("speed", 0) or 0),
        "font": kfonts.normalize_font(st.get("font") or _load_preset_config().get(st["id"], {}).get("font")),
        "started_at": st.get("started_at"),
    }
    if st["id"] == "busy_timer":
        now = time.time()
        out.update({
            "duration": int(st.get("duration", 0) or 0),
            "total": int(st.get("total", 0) or 0),
            "on_finish": st.get("on_finish", "free"),
            "fired": bool(st.get("fired")),
            "remaining": 0 if st.get("fired") else max(0, int(math.ceil(float(st.get("ends_at", now)) - now))),
            "fired_left": max(0.0, round(TIMER_BLINK_SECONDS - (now - float(st.get("fired_at", now))), 1)) if st.get("fired") else 0.0,
        })
    return out


class PresetConfigReq(BaseModel):
    id: str
    animation: Optional[str] = None
    speed: Optional[int] = Field(default=None, ge=0, le=100)
    duration_min: Optional[int] = Field(default=None, ge=1, le=1440)
    on_finish: Optional[str] = None
    text: Optional[str] = None
    font: Optional[str] = None


class PresetStartReq(BaseModel):
    id: str
    animation: Optional[str] = None
    speed: Optional[int] = Field(default=None, ge=0, le=100)
    duration_min: Optional[int] = Field(default=None, ge=1, le=1440)
    duration_seconds: Optional[int] = Field(default=None, ge=1, le=86400)
    on_finish: Optional[str] = None
    text: Optional[str] = None
    font: Optional[str] = None


def _preset_apply_overrides(cfg: dict, req, pid: str | None = None) -> dict:
    if getattr(req, "font", None) is not None:
        # Legacy font ids from old configs/UI are accepted and normalised to the single face.
        cfg["font"] = kfonts.normalize_font(req.font)
    if req.animation is not None:
        allowed = spresets.PRESET_ANIMS.get(pid, spresets.ANIM_IDS) if pid else spresets.ANIM_IDS
        if req.animation not in spresets.ANIM_IDS:
            raise HTTPException(400, "unknown animation")
        if req.animation not in allowed:
            raise HTTPException(400, f"animation {req.animation!r} is not available for this preset")
        cfg["animation"] = req.animation
    if req.duration_min is not None:
        cfg["duration_min"] = int(req.duration_min)
    if req.on_finish is not None:
        if req.on_finish not in spresets.FINISH_IDS:
            raise HTTPException(400, "unknown on_finish")
        cfg["on_finish"] = req.on_finish
    if getattr(req, "text", None) is not None:
        txt = str(req.text).strip()
        if pid not in (None, "busy_timer"):
            raise HTTPException(400, "custom text is only available for ПОМОДОРО")
        if not spresets.text_fits(txt, font=cfg.get("font", kfonts.DEFAULT_FONT)):
            raise HTTPException(400, f"text must be 1..{spresets.max_text_chars()} characters")
        cfg["text"] = txt
    return cfg


@app.get("/api/presets")
async def presets_meta():
    cfg = _load_preset_config()
    items = []
    for d in spresets.ALL_DEFS:
        item = dict(d)
        item["config"] = dict(cfg[d["id"]])
        allowed = spresets.PRESET_ANIMS.get(d["id"], spresets.ANIM_IDS)
        item["animations"] = [a for a in spresets.ANIMATIONS if a["id"] in allowed]
        if d["id"] == "busy_timer":
            item["max_chars"] = spresets.max_text_chars(64)
        items.append(item)
    return {
        "presets": items,
        "animations": spresets.ANIMATIONS,
        "finish_options": spresets.FINISH_OPTIONS,
        "fonts": kfonts.FONT_OPTIONS,
        "font": kfonts.normalize_font(cfg["busy"].get("font")),
    }


@app.get("/api/presets/state")
async def presets_state():
    return _preset_status()


@app.put("/api/presets/config")
async def presets_config(req: PresetConfigReq):
    cfg = _load_preset_config()
    spd = int(_load_settings().get("speed", 25))
    if req.id == "*":
        if req.font is None:
            raise HTTPException(400, "unknown font")
        req.font = kfonts.normalize_font(req.font)
        for pid, vals in cfg.items():
            vals["font"] = req.font
            vals["speed"] = spd
        _save_preset_config(cfg)
        st = _pstate()
        if st.get("active") and st.get("font") != req.font:
            st["font"] = req.font
            if st.get("id") == "busy_timer":
                now = time.time()
                st["next_block_start"] = now
                st["next_push_at"] = now
                st["last_conn_check"] = 0
                st["was_connected"] = False
                _save_pstate(st)
                _preset_sync_panel_state(st)
            else:
                _save_pstate(st)
                _preset_sync_panel_state(st)
                await _preset_push_persistent(st)
        return {"ok": True, "font": req.font}

    if req.id not in spresets.DEF_BY_ID:
        raise HTTPException(404, "unknown preset")
    target = cfg[req.id]
    _preset_apply_overrides(target, req, req.id)
    if req.font is not None:
        req.font = kfonts.normalize_font(req.font)
        for vals in cfg.values():
            vals["font"] = req.font
    if req.id == "busy_timer":
        target["duration_min"] = max(1, min(1440, int(target.get("duration_min", 25))))
    else:
        target.pop("duration_min", None)
        target.pop("on_finish", None)
    target["speed"] = spd
    _save_preset_config(cfg)
    st = _pstate()
    if st.get("active") and st.get("id") == req.id:
        prev_anim = st.get("animation")
        prev_text = st.get("text")
        prev_font = st.get("font")
        st["animation"] = target.get("animation", st.get("animation"))
        st["speed"] = int(target.get("speed", st.get("speed", 0)))
        st["font"] = kfonts.normalize_font(target.get("font", st.get("font")))
        if req.id == "busy_timer":
            st["on_finish"] = target.get("on_finish", st.get("on_finish", "free"))
            st["text"] = target.get("text", st.get("text", spresets.POMODORO_TEXT_DEFAULT))
            if st["animation"] != prev_anim or st["text"] != prev_text or st["font"] != prev_font:
                now = time.time()
                st["next_block_start"] = now
                st["next_push_at"] = now
                st["last_conn_check"] = 0
                st["was_connected"] = False
        else:
            _save_pstate(st)
            _preset_sync_panel_state(st)
            await _preset_push_persistent(st)
        if req.id == "busy_timer":
            _save_pstate(st)
            _preset_sync_panel_state(st)
    return {"ok": True, "id": req.id, "config": cfg[req.id]}


@app.post("/api/presets/start")
async def presets_start(req: PresetStartReq):
    if req.id not in spresets.DEF_BY_ID:
        raise HTTPException(404, "unknown preset")
    cfg_all = _load_preset_config()
    cfg = cfg_all[req.id]
    _preset_apply_overrides(cfg, req, req.id)
    if req.font is not None:
        req.font = kfonts.normalize_font(req.font)
        for vals in cfg_all.values():
            vals["font"] = req.font
    cfg["speed"] = int(_load_settings().get("speed", 25))
    if req.id == "busy_timer":
        cfg["duration_min"] = max(1, min(1440, int(cfg.get("duration_min", 25))))
    _save_preset_config(cfg_all)

    old = _pstate()
    resume = old.get("resume") if old.get("active") and old.get("resume") is not None else _panel_resume_snapshot()
    _modes_off()  # stops timer/clock/scene and clears old preset state
    now = time.time()
    if req.id == "busy_timer":
        duration = int(req.duration_seconds) if req.duration_seconds else int(cfg.get("duration_min", 25)) * 60
        duration = max(1, min(86400, duration))
        st = {
            "active": True, "id": "busy_timer",
            "animation": cfg.get("animation", "slide"),
            "speed": int(cfg.get("speed", 0)),
            "font": kfonts.normalize_font(cfg.get("font")),
            "text": (cfg.get("text") if str(cfg.get("text") or "").strip() not in ("", "ЗАНЯТ", "BUSY") else spresets.preset_text("busy_timer", _ui_lang())),
            "started_at": now, "duration": duration, "total": duration,
            "ends_at": now + duration, "on_finish": cfg.get("on_finish", "free"),
            "resume": resume, "fired": False, "fired_at": 0,
            "next_block_start": now, "next_push_at": now,
            "last_push": 0, "last_attempt": 0, "last_key": "",
            "last_conn_check": 0, "was_connected": False,
        }
        _save_pstate(st)
        _preset_sync_panel_state(st)
        await _preset_tick()
        st = _pstate()
        return {"ok": True, "pushed": bool(st.get("last_push")), "status": _preset_status()}
    ok = await _preset_apply_persistent(req.id, cfg, resume)
    return {"ok": True, "pushed": bool(ok), "pending": not bool(ok), "status": _preset_status()}


@app.post("/api/presets/stop")
async def presets_stop():
    st = _pstate()
    if not st.get("active"):
        return {"ok": True, "restored": False}
    resume = st.get("resume")
    _save_pstate({"active": False})
    restored = await _restore_previous_mode(resume)
    return {"ok": True, "restored": bool(restored)}


@app.get("/api/presets/{preset_id}/preview")
async def preset_preview(preset_id: str, animation: str = "static", speed: Optional[int] = None,
                         duration_min: int = 25, text: Optional[str] = None, font: Optional[str] = None,
                         lang: Optional[str] = None):
    if preset_id not in spresets.DEF_BY_ID:
        raise HTTPException(404, "unknown preset")
    if animation not in spresets.ANIM_IDS:
        raise HTTPException(400, "unknown animation")
    sp = int(_load_settings().get("speed", 25)) if speed is None else int(speed)
    speed = max(0, min(100, sp))
    data = _preset_preview_bytes(preset_id, animation, speed, duration_min, text, font, lang)
    return Response(content=data, media_type="image/gif", headers={"Cache-Control": "no-cache"})


async def _apply_global_speed(speed: int) -> None:
    """Apply the common speed slider to whatever is currently on the panel."""
    now = time.time()
    t = _load_timer()
    if t.get("running") or t.get("paused") or t.get("fired"):
        return  # timer digits run once per second; speed does not apply
    st = _pstate()
    if st.get("active"):
        st["speed"] = int(speed)
        if st.get("id") == "busy_timer":
            # next 1-second block must use the new speed immediately
            st["next_block_start"] = now
            st["next_push_at"] = now
            st["last_conn_check"] = 0
            st["was_connected"] = False
            _save_pstate(st)
            _preset_sync_panel_state(st)
        else:
            _save_pstate(st)
            _preset_sync_panel_state(st)
            await _preset_push_persistent(st)
        return
    if _load_clock().get("enabled"):
        return  # clocks tick by wall time, not by speed
    if weather.load_state().get("active") or astro.load_state().get("active") or extras.load_events().get("active") or extras.load_finance().get("active"):
        return
    ps = _load_panel_state()
    if not ps or not isinstance(ps, dict):
        return
    kind = ps.get("kind")
    if kind == "scene":
        try:
            await _send_scene(ps.get("id", "matrix"), int(speed), 1)
            ps["speed"] = int(speed)
            _save_panel_state(ps)
            sc = _load_scene()
            if sc.get("active"):
                sc["speed"] = int(speed)
                _save_scene(sc)
        except Exception:  # noqa: BLE001
            pass
    elif kind == "text":
        payload = ps.get("payload") or {}
        if payload.get("once"):
            return
        try:
            p2 = dict(payload)
            p2["speed"] = int(speed)
            await _deliver_text(TextReq(**p2))
            ps["payload"] = p2
            _save_panel_state(ps)
        except Exception:  # noqa: BLE001
            pass


def _preset_preview_bytes(preset_id: str, animation: str, speed: int, duration_min: int = 25,
                          text: Optional[str] = None, font: Optional[str] = None,
                          lang: Optional[str] = None) -> bytes:
    d = spresets.DEF_BY_ID[preset_id]
    cfg_all = _load_preset_config()
    pfont = kfonts.normalize_font(font or cfg_all.get(preset_id, {}).get("font"))
    lang = _ui_lang(lang)
    if preset_id == "busy_timer":
        mins = max(1, min(1440, int(duration_min)))
        if text is None:
            txt = str(cfg_all["busy_timer"].get("text") or "").strip()
            if txt in ("", "ЗАНЯТ", "BUSY"):
                txt = spresets.preset_text("busy_timer", lang)
        else:
            txt = str(text).strip()
            if not spresets.text_fits(txt, font=pfont):
                raise HTTPException(400, f"text must be 1..{spresets.max_text_chars()} characters")
        return spresets.build_timed_preview(d["color"], animation, speed,
                                            remaining=mins * 60, total=mins * 60, text=txt, font=pfont)
    return spresets.build_status_gif(spresets.preset_text(preset_id, lang), d["color"], animation, speed, font=pfont)


@app.get("/api/presets/{preset_id}/sprite")
async def preset_sprite(preset_id: str, animation: str = "static", speed: Optional[int] = None,
                        duration_min: int = 25, text: Optional[str] = None, font: Optional[str] = None,
                        lang: Optional[str] = None):
    """Horizontal PNG sprite of the preset preview frames + real GIF interval (for the main LED)."""
    if preset_id not in spresets.DEF_BY_ID:
        raise HTTPException(404, "unknown preset")
    if animation not in spresets.ANIM_IDS:
        raise HTTPException(400, "unknown animation")
    sp = int(_load_settings().get("speed", 25)) if speed is None else int(speed)
    sp = max(0, min(100, sp))
    data = _preset_preview_bytes(preset_id, animation, sp, duration_min, text, font, lang)
    im = Image.open(io.BytesIO(data))
    n = getattr(im, "n_frames", 1)
    frames = []
    interval = 50
    for i in range(n):
        im.seek(i)
        frames.append(im.convert("RGB").copy())
        if i == 0:
            interval = int(im.info.get("duration") or 50)
    w, h = frames[0].size
    sprite = Image.new("RGB", (w * n, h), (0, 0, 0))
    for i, fr in enumerate(frames):
        sprite.paste(fr, (i * w, 0))
    buf = io.BytesIO()
    sprite.save(buf, "PNG")
    return Response(content=buf.getvalue(), media_type="image/png", headers={
        "X-Frames": str(n), "X-Interval": str(interval), "X-Width": str(w), "X-Height": str(h),
        "Cache-Control": "no-cache",
    })


# --------------------------------------------------------------------------- weather mode

_weather_lock = asyncio.Lock()


def _weather_off() -> None:
    st = weather.load_state()
    if st.get("active"):
        st["active"] = False
        weather.save_state(st)


async def _push_weather(force: bool = False, fc: dict | None = None) -> bool:
    """Push the weather GIF when the forecast changes or when force=True (bypassing the key check)."""
    if _splash_active():
        return False
    st = weather.load_state()
    if not st.get("active"):
        return False
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    now = time.time()
    city = st["city"]
    screen_sec = weather.clamp_screen_sec(st.get("screen_sec"))
    if fc is None:
        try:
            fc = await weather.get_forecast(city)
        except weather.WeatherError:
            if now - float(st.get("last_attempt", 0)) < 0.5:
                return False
            st["last_attempt"] = now
            weather.save_state(st)
            return False
    key = weather.forecast_key(fc) + "|" + str(round(screen_sec, 2))
    if not force and key == st.get("last_key"):
        return False
    if not force and now - float(st.get("last_attempt", 0)) < 0.8:
        return False
    async with _weather_lock:
        st = weather.load_state()
        if not st.get("active"):
            return False
        screen_sec = weather.clamp_screen_sec(st.get("screen_sec"))
        key = weather.forecast_key(fc) + "|" + str(round(screen_sec, 2))
        if not force and key == st.get("last_key"):
            return False
        st["last_attempt"] = time.time()
        weather.save_state(st)
        try:
            media = await asyncio.to_thread(weather.build_media, fc, screen_sec)
            await bridge.call("POST", "/gif",
                              files={"file": ("weather.gif", media["gif"], "image/gif")},
                              data={"speed": "600", "raw": "true"})
        except Exception:  # noqa: BLE001
            return False
        st = weather.load_state()
        if not st.get("active"):
            return False
        st["last_key"] = key
        st["last_push"] = time.time()
        weather.save_state(st)
        return True


class WeatherSettingsReq(BaseModel):
    city_id: Optional[str] = None
    name: Optional[str] = None
    country: Optional[str] = None
    admin1: Optional[str] = None
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lon: Optional[float] = Field(default=None, ge=-180, le=180)


@app.get("/api/weather/cities")
async def weather_cities():
    return {"cities": weather.public_cities()}


@app.get("/api/weather/search")
async def weather_search(q: str = ""):
    lang = str(_load_settings().get("lang") or "en")
    return {"results": await weather.search_cities(q, lang=lang)}


@app.get("/api/weather")
async def weather_info():
    st = weather.load_state()
    out = {"city": st["city"], "active": bool(st.get("active")),
           "screen_sec": weather.clamp_screen_sec(st.get("screen_sec")), "forecast": None, "error": None}
    try:
        out["forecast"] = await weather.get_forecast(st["city"])
    except weather.WeatherError as e:
        out["error"] = str(e)
    return out


@app.put("/api/weather/settings")
async def weather_set_city(req: WeatherSettingsReq):
    city = weather.make_city(req.city_id, req.name, req.country, req.lat, req.lon, req.admin1)
    if not city:
        raise HTTPException(400, "unknown city")
    st = weather.load_state()
    st["city"] = city
    st["last_key"] = ""
    st["last_attempt"] = 0
    weather.save_state(st)
    pushed = False
    if st.get("active"):
        pushed = await _push_weather(force=True)
    return {"ok": True, "city": city, "pushed": bool(pushed)}


class ScreenSecReq(BaseModel):
    screen_sec: float = Field(ge=2, le=120)


@app.put("/api/weather/prefs")
async def weather_set_prefs(req: ScreenSecReq):
    st = weather.load_state()
    st["screen_sec"] = weather.clamp_screen_sec(req.screen_sec)
    st["last_key"] = ""
    st["last_attempt"] = 0
    weather.save_state(st)
    pushed = await _push_weather(force=True) if st.get("active") else False
    return {"ok": True, "screen_sec": st["screen_sec"], "pushed": bool(pushed)}


@app.post("/api/weather/show")
async def weather_show():
    _modes_off()
    st = weather.load_state()
    st["active"] = True
    st["last_key"] = ""
    st["last_attempt"] = 0
    st["last_push"] = 0
    st["was_connected"] = False
    weather.save_state(st)
    _save_panel_state({"kind": "weather"})
    fc = None
    err = None
    try:
        fc = await weather.get_forecast(st["city"])
    except weather.WeatherError as e:
        err = str(e)
    pushed = await _push_weather(force=True, fc=fc) if fc is not None else False
    return {"ok": True, "pushed": bool(pushed), "forecast": fc, "error": err}


@app.post("/api/weather/stop")
async def weather_stop():
    _weather_off()
    return {"ok": True}


@app.post("/api/weather/refresh")
async def weather_refresh():
    st = weather.load_state()
    try:
        fc = await weather.get_forecast(st["city"], force=True)
    except weather.WeatherError as e:
        raise HTTPException(502, f"weather unavailable: {e}")
    pushed = await _push_weather(force=True, fc=fc) if st.get("active") else False
    return {"ok": True, "pushed": bool(pushed), "forecast": fc}


@app.get("/api/weather/preview")
async def weather_preview():
    st = weather.load_state()
    try:
        fc = await weather.get_forecast(st["city"])
    except weather.WeatherError as e:
        raise HTTPException(502, f"weather unavailable: {e}")
    media = await asyncio.to_thread(weather.build_media, fc, weather.clamp_screen_sec(st.get("screen_sec")))
    return Response(content=media["gif"], media_type="image/gif",
                    headers={"Cache-Control": "no-cache"})


@app.get("/api/weather/sprite")
async def weather_sprite():
    st = weather.load_state()
    try:
        fc = await weather.get_forecast(st["city"])
    except weather.WeatherError as e:
        raise HTTPException(502, f"weather unavailable: {e}")
    media = await asyncio.to_thread(weather.build_media, fc, weather.clamp_screen_sec(st.get("screen_sec")))
    return Response(content=media["sprite"], media_type="image/png",
                    headers={"X-Frames": str(media["frames"]),
                             "X-Interval": str(media["interval_ms"]),
                             "Cache-Control": "no-cache"})


# --------------------------------------------------------------------------- astronomy & daylight

_astro_lock = asyncio.Lock()


def _astro_off() -> None:
    st = astro.load_state()
    if st.get("active"):
        st["active"] = False
        astro.save_state(st)


def _astro_city_and_tz() -> tuple[dict, str]:
    city = weather.load_state().get("city") or {"name": "Москва", "country": "Россия", "lat": 55.7558, "lon": 37.6173}
    tz_name = _load_settings().get("tz") or "Europe/Moscow"
    return city, tz_name


async def _push_astro(force: bool = False) -> bool:
    if _splash_active():
        return False
    st = astro.load_state()
    if not st.get("active"):
        return False
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    city, tz_name = _astro_city_and_tz()
    now_dt = _now_local()
    # Refresh key every 30 minutes (or whenever city / timezone / date / screen interval changes)
    now = time.time()
    slot = int(now // 1800)
    screen_sec = astro.clamp_screen_sec(st.get("screen_sec"))
    key = f"{city.get('lat')},{city.get('lon')}|{tz_name}|{now_dt.strftime('%Y-%m-%d')}|{slot}|{_ui_lang()}|{screen_sec:.1f}"
    if not force and key == st.get("last_key"):
        return False
    if not force and (now - float(st.get("last_attempt") or 0)) < 1.0:
        return False
    st["last_attempt"] = now
    astro.save_state(st)
    async with _astro_lock:
        try:
            media = await asyncio.to_thread(astro.build_media, city, tz_name, now_dt, _ui_lang(), screen_sec)
            await bridge.call("POST", "/gif",
                              files={"file": ("astro.gif", media["gif"], "image/gif")},
                              data={"speed": "600", "raw": "true"})
        except Exception:  # noqa: BLE001
            return False
        st = astro.load_state()
        if not st.get("active"):
            return False
        st["last_key"] = key
        st["last_push"] = time.time()
        astro.save_state(st)
        return True


@app.get("/api/astro")
async def astro_get():
    city, tz_name = _astro_city_and_tz()
    st = astro.load_state()
    summary = await asyncio.to_thread(astro.get_summary, city, tz_name, _now_local(), _ui_lang())
    return {"active": bool(st.get("active")), "tz": tz_name,
            "screen_sec": astro.clamp_screen_sec(st.get("screen_sec")), "summary": summary}


@app.put("/api/astro/prefs")
async def astro_set_prefs(req: ScreenSecReq):
    st = astro.load_state()
    st["screen_sec"] = astro.clamp_screen_sec(req.screen_sec)
    st["last_key"] = ""
    st["last_attempt"] = 0
    astro.save_state(st)
    pushed = await _push_astro(force=True) if st.get("active") else False
    return {"ok": True, "screen_sec": st["screen_sec"], "pushed": bool(pushed)}


@app.post("/api/astro/show")
async def astro_show():
    _modes_off()
    st = astro.load_state()
    st["active"] = True
    st["last_key"] = ""
    st["last_attempt"] = 0
    astro.save_state(st)
    _save_panel_state({"kind": "astro"})
    pushed = await _push_astro(force=True)
    return {"ok": True, "pushed": bool(pushed)}


@app.post("/api/astro/stop")
async def astro_stop():
    _astro_off()
    return {"ok": True}


@app.get("/api/astro/moon.png")
async def astro_moon_png():
    city, tz_name = _astro_city_and_tz()
    summary = await asyncio.to_thread(astro.get_summary, city, tz_name, _now_local(), _ui_lang())
    png = await asyncio.to_thread(astro.moon_icon_png, summary["moon"]["phase"], 6)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-cache"})


@app.get("/api/astro/preview")
async def astro_preview(lang: Optional[str] = None):
    city, tz_name = _astro_city_and_tz()
    st = astro.load_state()
    media = await asyncio.to_thread(astro.build_media, city, tz_name, _now_local(), _ui_lang(lang), astro.clamp_screen_sec(st.get("screen_sec")))
    return Response(content=media["gif"], media_type="image/gif", headers={"Cache-Control": "no-cache"})


@app.get("/api/astro/sprite")
async def astro_sprite(lang: Optional[str] = None):
    city, tz_name = _astro_city_and_tz()
    st = astro.load_state()
    media = await asyncio.to_thread(astro.build_media, city, tz_name, _now_local(), _ui_lang(lang), astro.clamp_screen_sec(st.get("screen_sec")))
    return Response(
        content=media["sprite"],
        media_type="image/png",
        headers={
            "X-Frames": str(media["frames"]),
            "X-Interval": str(media["interval_ms"]),
            "Cache-Control": "no-cache",
        },
    )


# --------------------------------------------------------------------------- ecology (AQI / UV / Kp)

_eco_lock = asyncio.Lock()


def _eco_off() -> None:
    st = eco.load_state()
    if st.get("active"):
        st["active"] = False
        eco.save_state(st)


async def _push_eco(force: bool = False) -> bool:
    if _splash_active():
        return False
    st = eco.load_state()
    if not st.get("active"):
        return False
    city, _ = _astro_city_and_tz()
    summary = await eco.get_summary(city, force=force, lang=_ui_lang())
    key = eco.summary_key(summary)
    now = time.time()
    if not force and key == st.get("last_key"):
        return False
    if not force and (now - float(st.get("last_attempt") or 0)) < 1.0:
        return False
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    st["last_attempt"] = now
    eco.save_state(st)
    async with _eco_lock:
        try:
            media = await asyncio.to_thread(eco.build_media_from_summary, summary)
            await bridge.call("POST", "/gif",
                              files={"file": ("eco.gif", media["gif"], "image/gif")},
                              data={"speed": "600", "raw": "true"})
        except Exception:  # noqa: BLE001
            return False
        st = eco.load_state()
        if not st.get("active"):
            return False
        st["last_key"] = key
        st["last_push"] = time.time()
        eco.save_state(st)
        return True


@app.get("/api/eco")
async def eco_get(refresh: bool = False):
    city, _ = _astro_city_and_tz()
    st = eco.load_state()
    summary = await eco.get_summary(city, force=bool(refresh), lang=_ui_lang())
    return {"active": bool(st.get("active")), "summary": summary}


@app.post("/api/eco/show")
async def eco_show():
    _modes_off()
    st = eco.load_state()
    st["active"] = True
    st["last_key"] = ""
    st["last_attempt"] = 0
    eco.save_state(st)
    _save_panel_state({"kind": "eco"})
    pushed = await _push_eco(force=True)
    asyncio.create_task(ha_mqtt.mqtt_bridge.publish_panel_state(mode="eco"))
    return {"ok": True, "pushed": bool(pushed)}


@app.post("/api/eco/stop")
async def eco_stop():
    _eco_off()
    return {"ok": True}


@app.get("/api/eco/preview")
async def eco_preview(lang: Optional[str] = None):
    city, _ = _astro_city_and_tz()
    summary = await eco.get_summary(city, lang=_ui_lang(lang))
    media = await asyncio.to_thread(eco.build_media_from_summary, summary)
    return Response(content=media["gif"], media_type="image/gif", headers={"Cache-Control": "no-cache"})


@app.get("/api/eco/sprite")
async def eco_sprite(lang: Optional[str] = None):
    city, _ = _astro_city_and_tz()
    summary = await eco.get_summary(city, lang=_ui_lang(lang))
    media = await asyncio.to_thread(eco.build_media_from_summary, summary)
    return Response(
        content=media["sprite"],
        media_type="image/png",
        headers={
            "X-Frames": str(media["frames"]),
            "X-Interval": str(media["interval_ms"]),
            "Cache-Control": "no-cache",
        },
    )


# --------------------------------------------------------------------------- Home Assistant / MQTT / Notify / Sensors

_sensors_lock = asyncio.Lock()
_notify_task: asyncio.Task | None = None
_notify_active: dict | None = None


def _sensors_off() -> None:
    st = ha_mqtt.load_sensors()
    if st.get("active"):
        st["active"] = False
        ha_mqtt.save_sensors(st)


async def _push_sensors(force: bool = False) -> bool:
    if _splash_active():
        return False
    st = ha_mqtt.load_sensors()
    if not st.get("active"):
        return False
    cards = [c for c in (st.get("cards") or []) if c.get("enabled")]
    if not cards:
        return False
    now = time.time()
    rotate = max(3, min(60, int(st.get("rotate_s") or 6)))
    started = float(st.get("started_at") or 0.0)
    if started <= 0:
        started = now
        st["started_at"] = now
        ha_mqtt.save_sensors(st)
    if (_playlist_auto_step_ctx("sensors") is not None
            and _playlist_sensors_screen_complete(now, sst=st)):
        # Playlist sensors step: current card played its full screen; yield to Playlist
        # instead of uploading the next card right at the boundary.
        return False
    idx = int(max(0.0, now - started) // rotate) % len(cards)
    card = cards[idx]
    key = f"{idx}|{card.get('id')}|{card.get('icon')}|{card.get('line1_value')}|{card.get('line1_color')}|{card.get('line2_value')}|{card.get('line2_color')}|{len(cards)}"
    if not force and key == st.get("last_key"):
        return False
    if not force and (now - float(st.get("last_attempt") or 0)) < 0.45:
        return False
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    st["last_attempt"] = now
    ha_mqtt.save_sensors(st)
    async with _sensors_lock:
        try:
            media = await asyncio.to_thread(ha_mqtt.build_sensor_media, card)
            if media.get("scrolls"):
                await bridge.call("POST", "/gif",
                                  files={"file": ("sensor.gif", media["gif"], "image/gif")},
                                  data={"speed": "600", "raw": "true"})
            else:
                img = ha_mqtt.render_sensor_card_frame(card)
                png = extras._encode_png(img)
                await bridge.call("POST", "/image",
                                  files={"file": ("sensor.png", png, "image/png")},
                                  data={"fit": "stretch"})
        except Exception:  # noqa: BLE001
            return False
        cur = ha_mqtt.load_sensors()
        if not cur.get("active"):
            return False
        cur["last_key"] = key
        cur["last_push"] = time.time()
        ha_mqtt.save_sensors(cur)
        return True


def _check_notify_token(request: Request) -> None:
    expected = (os.environ.get("KLED_API_TOKEN") or ha_mqtt.load_mqtt_config().get("api_token") or "").strip()
    if not expected:
        return
    auth = (request.headers.get("authorization") or "").strip()
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    hdr = (request.headers.get("x-api-token") or "").strip()
    qtok = (request.query_params.get("token") or "").strip()
    if expected not in (bearer, hdr, qtok):
        raise HTTPException(401, "неверный API-токен (X-API-Token / Authorization: Bearer)")


async def _trigger_notify_overlay(payload: dict) -> dict:
    global _notify_task, _notify_active, _splash_until
    prev = _notify_task
    if prev is not None and not prev.done():
        prev.cancel()
        try:
            await prev
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    media = await asyncio.to_thread(ha_mqtt.build_notify_media, payload)
    dur = max(3, min(120, int(media["duration"])))
    gen = _start_overlay(float(dur) + 1.0)
    _notify_active = {
        "text": str(payload.get("text") or "Уведомление")[:120],
        "icon": str(payload.get("icon") or "bell"),
        "color": str(payload.get("color") or ""),
        "font": str(payload.get("font") or "pixel"),
        "until": time.time() + dur,
        "media": media,
    }

    async def _runner() -> None:
        global _notify_active, _splash_until
        try:
            try:
                bst = await bridge.status()
                if bst.get("connected"):
                    await bridge.call("POST", "/gif",
                                      files={"file": ("notify.gif", media["gif"], "image/gif")},
                                      data={"speed": "600", "raw": "true"})
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(dur)
        finally:
            if _splash_gen == gen:
                _notify_active = None
                _splash_until = 0.0
                try:
                    await _restore_last_content(immediate=True)
                except Exception:  # noqa: BLE001
                    pass

    _notify_task = asyncio.create_task(_runner())
    return {"ok": True, "duration": dur, "frames": media["frames"]}


@app.post("/api/notify")
async def api_notify(request: Request, payload: dict):
    _check_notify_token(request)
    if not str(payload.get("text") or "").strip():
        raise HTTPException(400, "поле text не должно быть пустым")
    return await _trigger_notify_overlay(payload)


@app.post("/api/notify/dismiss")
async def api_notify_dismiss():
    global _notify_task, _notify_active, _splash_until
    t = _notify_task
    _notify_active = None
    _cancel_connect_splash()
    if t is not None and not t.done():
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    _notify_task = None
    try:
        await _restore_last_content(immediate=True)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@app.get("/api/mqtt")
async def mqtt_get():
    return {
        "config": ha_mqtt.public_mqtt_config(),
        "status": ha_mqtt.mqtt_bridge.status(),
        "notify_icons": ha_mqtt.NOTIFY_ICONS,
        "modes": ha_mqtt.HA_MODES,
    }


@app.put("/api/mqtt")
async def mqtt_put(payload: dict):
    cur = ha_mqtt.load_mqtt_config()
    for k in ("enabled", "tls"):
        if k in payload:
            cur[k] = bool(payload[k])
    for k in ("host", "username", "topic_prefix", "discovery_prefix", "device_name"):
        if k in payload and payload[k] is not None:
            cur[k] = str(payload[k]).strip()
    if "port" in payload:
        try:
            cur["port"] = max(1, min(65535, int(payload["port"])))
        except (TypeError, ValueError):
            pass
    if "password" in payload and payload["password"] is not None:
        pw = str(payload["password"])
        if pw != "••••••••":
            cur["password"] = pw
    if "api_token" in payload and payload["api_token"] is not None:
        tk = str(payload["api_token"]).strip()
        if tk != "••••••••":
            cur["api_token"] = tk
    ha_mqtt.save_mqtt_config(cur)
    cur = ha_mqtt.load_mqtt_config()
    ha_mqtt.save_mqtt_config(cur)
    await ha_mqtt.mqtt_bridge.restart()
    await asyncio.sleep(0.15)
    return {
        "ok": True,
        "config": ha_mqtt.public_mqtt_config(cur),
        "status": ha_mqtt.mqtt_bridge.status(),
    }


@app.get("/api/sensors")
async def sensors_get(lang: Optional[str] = None):
    st = ha_mqtt.load_sensors()
    ru = _ui_lang(lang) == "ru"
    for c in st.get("cards") or []:
        nm = str(c.get("name") or "").strip()
        if not ru:
            if nm == "Комната":
                c["name"] = "Room"
            elif nm == "Улица":
                c["name"] = "Outdoor"
            elif nm.startswith("Датчик "):
                c["name"] = "Sensor " + nm[7:]
        else:
            if nm == "Room":
                c["name"] = "Комната"
            elif nm == "Outdoor":
                c["name"] = "Улица"
            elif nm.startswith("Sensor "):
                c["name"] = "Датчик " + nm[7:]
    return {
        "state": st,
        "icons": ha_mqtt.SENSOR_ICONS,
        "mqtt": ha_mqtt.mqtt_bridge.status(),
    }


@app.put("/api/sensors")
async def sensors_put(payload: dict):
    st = ha_mqtt.load_sensors()
    if "rotate_s" in payload:
        try:
            st["rotate_s"] = max(3, min(60, int(payload["rotate_s"])))
        except (TypeError, ValueError):
            pass
    if isinstance(payload.get("cards"), list):
        st["cards"] = payload["cards"]
    if not st.get("cards"):
        st["active"] = False  # no cards left -> stop sensor rotation
    st["last_key"] = ""
    ha_mqtt.save_sensors(st)
    st = ha_mqtt.load_sensors()
    ha_mqtt.save_sensors(st)
    await ha_mqtt.mqtt_bridge.refresh_sensor_subscriptions()
    if st.get("active"):
        asyncio.create_task(_push_sensors(force=True))
    return {"ok": True, "state": st}


@app.post("/api/sensors/values")
async def sensors_push_values(request: Request, payload: dict):
    """REST endpoint for updating sensor card values without MQTT: {id, line1?, line2?}."""
    _check_notify_token(request)
    st = ha_mqtt.load_sensors()
    cid = str(payload.get("id") or "s1")
    card = next((c for c in (st.get("cards") or []) if c.get("id") == cid), None)
    if card is None and st.get("cards"):
        card = st["cards"][0]
    if card is None:
        raise HTTPException(404, "нет карточек датчиков")
    if "line1" in payload and payload["line1"] is not None:
        card["line1_value"] = ha_mqtt.extract_sensor_text(str(payload["line1"]), "", str(card.get("line1_suffix") or ""))
    if "line2" in payload and payload["line2"] is not None:
        card["line2_value"] = ha_mqtt.extract_sensor_text(str(payload["line2"]), "", str(card.get("line2_suffix") or ""))
    st["last_key"] = ""
    ha_mqtt.save_sensors(st)
    if st.get("active"):
        asyncio.create_task(_push_sensors(force=True))
    return {"ok": True, "card": card}


@app.post("/api/sensors/show")
async def sensors_show():
    _modes_off()
    st = ha_mqtt.load_sensors()
    if not any(c.get("enabled") for c in (st.get("cards") or [])):
        if st.get("cards"):
            st["cards"][0]["enabled"] = True
    st["active"] = True
    st["started_at"] = time.time()
    st["last_key"] = ""
    st["last_attempt"] = 0
    ha_mqtt.save_sensors(st)
    _save_panel_state({"kind": "sensors"})
    pushed = await _push_sensors(force=True)
    asyncio.create_task(ha_mqtt.mqtt_bridge.publish_panel_state(mode="sensors"))
    return {"ok": True, "pushed": bool(pushed)}


@app.post("/api/sensors/stop")
async def sensors_stop():
    _sensors_off()
    return {"ok": True}


@app.get("/api/sensors/preview")
async def sensors_preview(index: int = 0):
    st = ha_mqtt.load_sensors()
    cards = st.get("cards") or []
    if not cards:
        raise HTTPException(404, "no sensor cards")
    img = ha_mqtt.render_sensor_card_frame(cards[index % len(cards)])
    return Response(content=extras._encode_png(img), media_type="image/png", headers={"Cache-Control": "no-cache"})


def _current_ha_mode_name() -> str:
    if extras.load_playlist().get("active"):
        return "playlist"
    pst = _pstate()
    if pst.get("active"):
        pid = str(pst.get("id") or "free")
        if f"preset_{pid}" in ha_mqtt.HA_MODES:
            return f"preset_{pid}"
    if _load_clock().get("enabled"):
        return "clock"
    if weather.load_state().get("active"):
        return "weather"
    if astro.load_state().get("active"):
        return "astro"
    if eco.load_state().get("active"):
        return "eco"
    if ha_mqtt.load_sensors().get("active"):
        return "sensors"
    est_ha = extras.load_events()
    if est_ha.get("active") and extras.enabled_events(est_ha.get("items")):
        return "events"
    if extras.load_finance().get("active"):
        return "finance"
    return "clock"


async def _collect_mqtt_state() -> dict:
    sst = _load_settings()
    conn = False
    wifi_rssi = None
    ble_rssi = None
    try:
        gw = await bridge.call("GET", "/gateway")
        if isinstance(gw, dict):
            wifi_rssi = gw.get("rssi")
            p = gw.get("panel") or {}
            conn = bool(p.get("connected"))
            ble_rssi = p.get("rssi")
    except Exception:  # noqa: BLE001
        pass
    return {
        "power": bool(sst.get("power", True)),
        "brightness": int(sst.get("brightness", 80)),
        "mode": _current_ha_mode_name(),
        "panel_connected": conn,
        "wifi_rssi": wifi_rssi if isinstance(wifi_rssi, int) else None,
        "ble_rssi": ble_rssi if isinstance(ble_rssi, int) else None,
    }


async def _mqtt_telemetry_ticker() -> None:
    while True:
        await asyncio.sleep(15.0)
        try:
            if ha_mqtt.mqtt_bridge.connected:
                st = await _collect_mqtt_state()
                await ha_mqtt.mqtt_bridge.publish_panel_state(**st)
        except Exception:  # noqa: BLE001
            pass


async def _handle_mqtt_command(cmd: str, msg: str) -> None:
    if cmd == "sensors_updated":
        if ha_mqtt.load_sensors().get("active"):
            await _push_sensors(force=True)
        return
    if cmd == "dismiss":
        await api_notify_dismiss()
        await alarms_dismiss()
        await reminders_dismiss()
        return
    if cmd == "notify":
        raw = (msg or "").strip()
        if not raw:
            return
        if raw.startswith("{") and raw.endswith("}"):
            try:
                pl = json.loads(raw)
                if isinstance(pl, dict):
                    await _trigger_notify_overlay(pl)
                    return
            except Exception:  # noqa: BLE001
                pass
        await _trigger_notify_overlay({"text": raw, "icon": "bell", "duration": 10})
        return
    if cmd == "light_set":
        raw = (msg or "").strip()
        on_val: Optional[bool] = None
        br_val: Optional[int] = None
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    if "state" in obj:
                        on_val = str(obj["state"]).upper() == "ON"
                    if "brightness" in obj and obj["brightness"] is not None:
                        br_val = max(1, min(100, int(obj["brightness"])))
            except Exception:  # noqa: BLE001
                pass
        elif raw.upper() in ("ON", "OFF"):
            on_val = (raw.upper() == "ON")
        if br_val is not None:
            try:
                await brightness(BrightnessReq(level=br_val))
            except Exception:  # noqa: BLE001
                pass
        if on_val is not None:
            try:
                await power(PowerReq(on=on_val))
            except Exception:  # noqa: BLE001
                pass
        return
    if cmd == "mode_set":
        m = (msg or "").strip()
        try:
            if m == "clock":
                await clock_start(ClockReq(style=_load_clock().get("style", "minimal"),
                                           color=_load_clock().get("color", "00ff88"),
                                           h24=bool(_load_clock().get("h24", True))))
            elif m == "weather":
                await weather_show()
            elif m == "astro":
                await astro_show()
            elif m == "eco":
                await eco_show()
            elif m == "sensors":
                await sensors_show()
            elif m == "events":
                await events_show()
            elif m == "finance":
                await finance_show()
            elif m == "playlist":
                await playlist_start()
            elif m in ("preset_free", "preset_busy", "preset_call"):
                pid = m.replace("preset_", "")
                cfg = _load_preset_config().get(pid, {})
                await preset_start(pid, PresetStartReq(animation=cfg.get("animation"), font=cfg.get("font")))
        except Exception:  # noqa: BLE001
            pass
        try:
            await ha_mqtt.mqtt_bridge.publish_panel_state(mode=_current_ha_mode_name())
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- events / reminders / finance / playlist / alarm

_events_lock = asyncio.Lock()
_finance_lock = asyncio.Lock()
_playlist_lock = asyncio.Lock()
_playlist_is_active_fast: bool = False
_playlist_text_state: dict = {"started_at": 0.0, "scrolls": False, "cycle_s": 0.0, "text": ""}
_alarm_holding = False
_sleep_holding = False
_reminder_task: asyncio.Task | None = None
_reminder_active: dict | None = None


def _events_off() -> None:
    st = extras.load_events()
    if st.get("active"):
        st["active"] = False
        extras.save_events(st)


def _sync_yearly_events_now(st: Optional[dict] = None, now_dt: Optional[datetime] = None) -> dict:
    """Sync yearly event dates using local timezone `_now_local()` and invalidate cache if rolled."""
    st = st if isinstance(st, dict) else extras.load_events()
    dt = now_dt or _now_local()
    if extras.sync_yearly_event_dates(st, dt):
        _reset_event_prefetch_cache()
    return st


async def _clear_panel_black() -> None:
    """Clear the physical panel to a black frame when an active mode runs out of enabled items."""
    try:
        bst = await bridge.status()
        if not bst.get("connected"):
            return
        w, h = await bridge.panel_size()
        png = extras._encode_png(Image.new("RGB", (int(w), int(h)), extras.BLACK))
        await bridge.call("POST", "/image",
                          files={"file": ("black.png", png, "image/png")},
                          data={"fit": "stretch"})
    except Exception:  # noqa: BLE001
        pass


def _finance_off() -> None:
    st = extras.load_finance()
    if st.get("active"):
        st["active"] = False
        extras.save_finance(st)


def _playlist_off() -> None:
    global _playlist_is_active_fast
    _playlist_is_active_fast = False
    st = extras.load_playlist()
    if st.get("active"):
        st["active"] = False
        extras.save_playlist(st)


def _event_index(st: dict, now: float | None = None) -> int:
    items = extras.enabled_events(st.get("items") or [])
    if not items:
        return 0
    try:
        return int(st.get("idx") or 0) % len(items)
    except (TypeError, ValueError):
        return 0


def _event_resolve_idx(st: dict, items: list[dict], default: int = 0) -> int:
    """Find the current event by id in a freshly sorted list (fallback to stored idx)."""
    if not items:
        return 0
    eid = str(st.get("event_id") or "")
    if not eid and st.get("sub_stage") == "cont":
        eid = str(st.get("cont_event_id") or "")
    if eid:
        for i, ev in enumerate(items):
            if str(ev.get("id") or "") == eid:
                return i
    try:
        idx = int(st.get("idx") or default)
    except (TypeError, ValueError):
        idx = default
    return min(max(0, idx), len(items) - 1)


def _event_total_s(event: dict, st: dict) -> float:
    """Logical duration of one event cycle: title screen + countdown/days screen."""
    screen_s = float(extras.normalize_event_screen_s(st.get("duration")))
    title_s = extras.event_title_duration(event, st)
    try:
        phase, val = extras.event_phase(event, _now_local())
    except Exception:  # noqa: BLE001
        phase, val = "days", 0
    if phase == "countdown":
        return title_s + screen_s
    if phase in ("days", "past"):
        return title_s + extras.event_days_screen_duration(event, st, val, False, _ui_lang())
    return max(title_s + screen_s, 14.5) if phase == "celebrate" else title_s + screen_s


# ---- Events RAM prefetch / strict screen FSM / hardware-timed GIF + SHOW_IMG prime pipeline
# Every event is a sequence of explicit screens:
#   title (static PNG or full-exit scrolling GIF) -> count (local N-second hardware countdown GIF)
#   title -> days (compact RLE-merged static GIF <= 30 s/frame or full-exit scrolling GIF) -> next title ...
#   cont (12-second balanced single-RPC hardware countdown GIF segments in countdown_lead_min window) -> celebrate_gif
# Hardware rules (P0AE AC6951C + ESP32 gateway v2.8.2):
#   1. Any file upload to panel flash (SEND_FILE 0x07, including the old background POST /stage)
#      immediately stops the active GIF decoder. Therefore Events NEVER calls POST /stage and
#      NEVER sends any BLE upload while an animated GIF (title_gif, scrolling days_gif, count_gif,
#      cont_gif, or celebrate_gif) is playing on screen (lead = 0.0).
#   2. During count_gif (5-60 s) and cont_gif (7-13 s balanced segments, <= 3.5 KB single-RPC),
#      AC6951C's 24 MHz crystal timer ticks seconds at an exact 1.000 s cadence with zero BLE traffic.
#   3. AC6951C mode_switch case 2 (SHOW_GIF, 0x1E1CF52) clears framebuffer 0xAF18 and adds +100 ms
#      startup before decoding frame 0, while its GIF delay adder (0x1E293E4) uses signed int16_t
#      (max 32,767 ms -> holds split at <= 30,000 ms). At every countdown/celebrate GIF transition,
#      POST /gif primes via SHOW_IMG (mode 8, using custom prime_b64 when the upload crosses an
#      integer second boundary) before SHOW_GIF (mode 2), and frame 0's first_delay_ms compensates
#      both the byte-calibrated BLE upload latency and the +100 ms SHOW_GIF startup.
_EVENT_MEDIA_CACHE_MAX = 12
_event_media_cache: dict[str, dict] = {}
_live_event_sprite_cache: dict[str, tuple[bytes, int, int, str]] = {}
_live_event_cd_memo: tuple[str, bytes] = ("", b"")
_event_prefetch_task: asyncio.Task | None = None
_event_prefetch_key: str = ""
_event_cache_epoch: int = 0
_event_gif_upload_s: float = 0.0
_event_small_gif_upload_s: float = 0.0
_event_img_upload_s: float = 0.0
_event_ble_scale: float = 0.0
_AC6951C_SHOW_GIF_STARTUP_S = 0.10
_EVENT_BLE_DEFAULT_BPS = 9000.0
_EVENT_BLE_RPC_OVERHEAD_S = 0.12
_EVENT_PRIME_PNG_EST_BYTES = 420
_EVENT_TARGET_EPS = 0.003


def _reset_event_prefetch_cache() -> None:
    """Invalidate cached/prefetched Events media in RAM (used on language/config changes)."""
    global _event_prefetch_task, _event_prefetch_key, _event_cache_epoch, _live_event_cd_memo
    _event_cache_epoch += 1
    task = _event_prefetch_task
    if task is not None and not task.done():
        task.cancel()
    _event_prefetch_task = None
    _event_prefetch_key = ""
    _event_media_cache.clear()
    _live_event_sprite_cache.clear()
    _live_event_cd_memo = ("", b"")


def _event_raw_img_s(n_bytes: int = _EVENT_PRIME_PNG_EST_BYTES) -> float:
    return _EVENT_BLE_RPC_OVERHEAD_S + max(100, int(n_bytes)) / _EVENT_BLE_DEFAULT_BPS


def _event_raw_gif_s(n_bytes: int, primed: bool = True) -> float:
    p_s = _event_raw_img_s(_EVENT_PRIME_PNG_EST_BYTES) if primed else 0.0
    g_s = _EVENT_BLE_RPC_OVERHEAD_S + max(250, int(n_bytes)) / _EVENT_BLE_DEFAULT_BPS
    return p_s + g_s


def _event_eff_ble_scale() -> float:
    if _event_gif_upload_s <= 0 and _event_small_gif_upload_s <= 0 and _event_img_upload_s <= 0:
        return 1.0
    return max(0.35, min(3.0, _event_ble_scale if _event_ble_scale > 0 else 1.0))


def _event_est_countdown_bytes(n_ticks: int) -> int:
    return 280 + 244 * max(1, int(n_ticks))


def _record_event_upload(kind: str, dt: float, n_bytes: int = 0, primed: bool = True) -> None:
    """Track measured BLE upload latency and calibrate the linear byte-rate scale factor."""
    global _event_gif_upload_s, _event_small_gif_upload_s, _event_img_upload_s, _event_ble_scale
    if not (0.01 <= dt <= 12.0):
        return
    uninitialized = (
        _event_gif_upload_s <= 0 and _event_small_gif_upload_s <= 0 and _event_img_upload_s <= 0
    )
    if kind in ("title_gif", "celebrate_gif", "days_gif", "count_gif", "cont_gif"):
        raw_pred = _event_raw_gif_s(n_bytes if n_bytes > 0 else 3200, primed=primed)
        obs_scale = max(0.35, min(3.0, dt / max(0.05, raw_pred)))
        _event_ble_scale = obs_scale if (uninitialized or _event_ble_scale <= 0) else (
            0.65 * _event_ble_scale + 0.35 * obs_scale
        )
        if 0 < n_bytes <= 3500:
            _event_small_gif_upload_s = (
                dt if _event_small_gif_upload_s <= 0 else (0.6 * _event_small_gif_upload_s + 0.4 * dt)
            )
            if _event_gif_upload_s <= 0:
                _event_gif_upload_s = dt
        else:
            _event_gif_upload_s = dt if _event_gif_upload_s <= 0 else (0.6 * _event_gif_upload_s + 0.4 * dt)
    elif kind in ("title_png", "count_png"):
        raw_pred = _event_raw_img_s(n_bytes if n_bytes > 0 else _EVENT_PRIME_PNG_EST_BYTES)
        obs_scale = max(0.35, min(3.0, dt / max(0.05, raw_pred)))
        _event_ble_scale = obs_scale if (uninitialized or _event_ble_scale <= 0) else (
            0.65 * _event_ble_scale + 0.35 * obs_scale
        )
        _event_img_upload_s = dt if _event_img_upload_s <= 0 else (0.6 * _event_img_upload_s + 0.4 * dt)


def _event_est_prime_s() -> float:
    if _event_img_upload_s > 0:
        return max(0.03, min(1.5, _event_img_upload_s))
    return max(0.05, min(1.5, _event_eff_ble_scale() * _event_raw_img_s(_EVENT_PRIME_PNG_EST_BYTES)))


def _event_img_lead() -> float:
    if _event_img_upload_s > 0:
        return max(0.03, min(2.0, _event_img_upload_s))
    return _event_est_prime_s()


def _event_upload_lead(kind: str, n_bytes: int = 0) -> float:
    """How early to start uploading after a static title_png so the new screen lands on boundary."""
    return _event_est_prime_s()


def _event_estimated_gif_upload_s(
    kind: str,
    max_ticks: int = 0,
    n_bytes: int = 0,
    primed: bool = True,
) -> float:
    """Byte-calibrated POST /gif duration (SHOW_IMG prime + GIF upload) before SHOW_GIF starts."""
    est_b = int(n_bytes) if n_bytes > 0 else (
        _event_est_countdown_bytes(max_ticks) if max_ticks > 0 else 3200
    )
    prime_s = _event_est_prime_s() if primed else 0.0
    gif_only_s = _event_eff_ble_scale() * (
        _EVENT_BLE_RPC_OVERHEAD_S + max(250, est_b) / _EVENT_BLE_DEFAULT_BPS
    )
    return max(0.05, min(6.0, prime_s + gif_only_s))


def _event_calibrate_countdown(
    ev: dict,
    boundary_dt: datetime,
    max_ticks: int,
    est_u: Optional[float] = None,
    prev_end_val: Optional[int] = None,
    is_cont: bool = False,
) -> tuple[str, int, int, int, int]:
    """Calibrate (resolved_phase, start_val, prime_val, n_ticks, first_delay_ms) so local
    countdown GIFs account for byte-proportional BLE upload + AC6951C +100 ms SHOW_GIF startup."""
    try:
        ds_boundary = float(extras.event_seconds_left(ev, boundary_dt))
    except Exception:  # noqa: BLE001
        return ("countdown", 1, 1, 1, 1000)
    est_prime_s = _event_est_prime_s()
    sv_guess = max(1, min(86399, int(math.ceil(max(0.05, ds_boundary - 0.75)))))
    n_guess = (
        extras.plan_event_cont_ticks(sv_guess)
        if is_cont
        else max(1, min(int(max_ticks), sv_guess))
    )
    post_s = (
        float(est_u)
        if est_u is not None
        else _event_estimated_gif_upload_s(
            "cont_gif" if is_cont else "count_gif", max_ticks=n_guess, primed=True,
        )
    )
    ds_prime = ds_boundary - max(0.0, est_prime_s)
    ds_frame0 = ds_boundary - (max(0.0, post_s) + _AC6951C_SHOW_GIF_STARTUP_S)
    if ds_boundary <= _EVENT_TARGET_EPS or (
        ds_frame0 <= 0.12 and (prev_end_val is None or prev_end_val <= 1)
    ):
        return ("celebrate", 0, 0, 0, 1000)
    if prev_end_val is not None and prev_end_val > 1:
        want_next = prev_end_val - 1
        if ds_frame0 >= want_next - 1.12:
            start_val = max(1, min(86399, want_next))
            prime_val = start_val
        else:
            start_val = max(1, min(86399, min(want_next, int(math.ceil(max(0.05, ds_frame0))))))
            p_cand = int(math.ceil(max(0.05, ds_prime)))
            prime_val = max(start_val, min(86399, min(want_next, p_cand)))
    else:
        eff_ds = ds_frame0 if ds_frame0 > 0.05 else max(0.05, ds_boundary)
        start_val = max(1, min(86399, int(math.ceil(eff_ds))))
        eff_p = ds_prime if ds_prime > 0.05 else eff_ds
        prime_val = max(start_val, min(86399, int(math.ceil(eff_p))))
    n_ticks = (
        extras.plan_event_cont_ticks(start_val)
        if is_cont
        else max(1, min(int(max_ticks), start_val))
    )
    if est_u is None and n_ticks != n_guess:
        post_s = _event_estimated_gif_upload_s(
            "cont_gif" if is_cont else "count_gif", max_ticks=n_ticks, primed=True,
        )
        ds_frame0 = ds_boundary - (max(0.0, post_s) + _AC6951C_SHOW_GIF_STARTUP_S)
    rem_s = ds_frame0 - float(start_val - 1)
    q_ms = int(round(rem_s * 100.0)) * 10
    first_delay_ms = max(100, min(1400, q_ms))
    return ("countdown", start_val, prime_val, n_ticks, first_delay_ms)


def _event_cfg_snapshot(st: dict) -> dict:
    return {
        "font": st.get("font"),
        "color": st.get("color"),
        "duration": extras.normalize_event_screen_s(st.get("duration")),
    }


def _event_title_last_key(st: dict, idx: int, ev: dict, phase: str) -> str:
    prefix = "cdtitle" if phase == "countdown" else "title"
    return f"{prefix}:{idx}:{ev['id']}:{ev['name']}:{ev.get('color')}:{st.get('font')}:{st.get('color')}"


def _event_count_last_key(st: dict, idx: int, ev: dict, val: int) -> str:
    return f"cd:{idx}:{ev['id']}:{int(val)}:{ev.get('icon')}:{ev.get('color')}:{st.get('color')}"


def _event_cont_last_key(st: dict, idx: int, ev: dict, val: int) -> str:
    return (f"cont:{idx}:{ev['id']}:{int(val)}:{ev.get('icon')}:{ev.get('color')}:"
            f"{st.get('color')}:{st.get('font')}")


def _event_days_last_key(st: dict, idx: int, ev: dict, val: int, multi: bool, lang: str) -> str:
    return "|".join(str(x) for x in (
        idx, multi, int(val), ev["id"], ev["name"], ev["date"], ev.get("time"), ev["icon"],
        ev.get("color"), st.get("font"), st.get("color"),
        extras.normalize_event_screen_s(st.get("duration")), lang,
    ))


def _event_phase_at(ev: dict, now_dt: datetime) -> tuple[str, int]:
    """event_phase with a small boundary tolerance so a screen ending at the target
    switches directly to celebration instead of emitting a 00:00:00 countdown frame."""
    phase, val = extras.event_phase(ev, now_dt)
    if phase == "countdown":
        try:
            if extras.event_seconds_left(ev, now_dt) <= _EVENT_TARGET_EPS:
                return ("celebrate", 0)
        except Exception:  # noqa: BLE001
            pass
    return phase, val


def _event_target_spec(st: dict, ev: dict, idx: int, stage: str, phase: str, val: int,
                       now_dt: datetime, lang: str, multi: bool) -> dict:
    cfg = _event_cfg_snapshot(st)
    lang = extras.normalize_lang(lang)
    scrolls = False
    first_delay_ms: Optional[int] = None
    prime_val: Optional[int] = None
    n_ticks = 0
    if stage in ("count", "cont"):
        is_cont = stage == "cont"
        max_ticks = (
            extras.EVENT_CONT_SEGMENT_S
            if is_cont
            else extras.normalize_event_screen_s(cfg.get("duration"))
        )
        prev_end: Optional[int] = None
        if (
            is_cont
            and str(st.get("sub_stage") or "") == "cont"
            and str(st.get("cont_event_id") or "") == str(ev.get("id") or "")
        ):
            try:
                pe = int(st.get("cont_end_val") or 0)
                if pe > 0:
                    prev_end = pe
            except (TypeError, ValueError):
                prev_end = None
        c_ph, c_val, p_val, c_ticks, f_ms = _event_calibrate_countdown(
            ev, now_dt, max_ticks, prev_end_val=prev_end, is_cont=is_cont,
        )
        if c_ph == "celebrate":
            stage = "celebrate"
            phase = "celebrate"
            val = 0
        else:
            val = c_val
            prime_val = p_val
            n_ticks = c_ticks
            first_delay_ms = f_ms

    if stage == "title":
        scrolls = extras.event_title_mask(cfg, ev.get("name") or "").width > extras.W
        kind = "title_gif" if scrolls else "title_png"
        sub = "title"
        last_key = _event_title_last_key(st, idx, ev, phase)
    elif stage == "count":
        kind = "count_gif"
        sub = "count"
        val = max(1, min(86399, int(val)))
        last_key = _event_count_last_key(st, idx, ev, val)
    elif stage == "cont":
        kind = "cont_gif"
        sub = "cont"
        val = max(1, min(86399, int(val)))
        last_key = _event_cont_last_key(st, idx, ev, val)
    elif stage == "days":
        kind = "days_gif"
        sub = "days"
        scrolls = True
        last_key = _event_days_last_key(st, idx, ev, val, multi, lang)
    elif stage == "celebrate":
        kind = "celebrate_gif"
        sub = "celebrate"
        last_key = f"cel:{idx}:{ev['id']}:{ev['name']}:{ev.get('color')}:{st.get('font')}:{st.get('color')}"
    else:
        raise ValueError(f"unknown event screen stage: {stage}")
    return {
        "idx": idx, "ev": ev, "cfg": cfg, "lang": lang, "now_dt": now_dt,
        "multi": multi, "phase": phase, "val": int(val), "prime_val": prime_val, "kind": kind,
        "sub_stage": sub, "stage": stage, "last_key": last_key, "scrolls": scrolls,
        "first_delay_ms": first_delay_ms, "n_ticks": n_ticks,
    }


def _event_next_target(st: dict, items: list[dict], idx: int, now_dt: datetime):
    """Return (target_idx, target_stage, ev, phase, val) for the screen after the current one."""
    if not items:
        return None
    idx = min(max(0, int(idx)), len(items) - 1)
    stage = st.get("sub_stage") if st.get("sub_stage") in ("title", "count", "days", "celebrate", "cont") else "title"
    cur = items[idx]
    ph_cur, val_cur = _event_phase_at(cur, now_dt)
    if stage == "cont":
        # Continuous hardware GIF segments chain without rotating to other events until 00:00:00.
        try:
            ended_on_one = int(st.get("cont_end_val") or 0) == 1
        except (TypeError, ValueError):
            ended_on_one = False
        if ph_cur == "celebrate" or ended_on_one:
            return idx, "celebrate", cur, "celebrate", (val_cur if ph_cur == "celebrate" else 0)
        if ph_cur == "countdown":
            return idx, "cont", cur, ph_cur, max(1, val_cur)
        if ph_cur in ("days", "past"):
            return idx, "days", cur, ph_cur, val_cur
        return idx, "title", cur, ph_cur, val_cur
    # Entering the continuous window during any rotation screen pins the next screen to
    # the nearest upcoming event's uninterrupted countdown.
    choice = extras.event_continuous_choice(items, now_dt, st)
    if choice is not None:
        cidx, cev, _cds = choice
        phc, valc = _event_phase_at(cev, now_dt)
        if phc == "countdown":
            return cidx, "cont", cev, phc, max(1, valc)
    if stage == "title":
        if ph_cur == "celebrate":
            return idx, "celebrate", cur, ph_cur, val_cur
        if ph_cur == "countdown":
            return idx, "count", cur, ph_cur, max(1, val_cur)
        return idx, "days", cur, ph_cur, val_cur
    if stage == "count":
        try:
            cnt_ended_on_one = int(st.get("cont_end_val") or 0) == 1
        except (TypeError, ValueError):
            cnt_ended_on_one = False
        if ph_cur == "celebrate" or cnt_ended_on_one:
            return idx, "celebrate", cur, "celebrate", (val_cur if ph_cur == "celebrate" else 0)
        nxt = (idx + 1) % len(items)
    elif stage == "days":
        if ph_cur == "celebrate":
            return idx, "celebrate", cur, ph_cur, val_cur
        if len(items) <= 1:
            if ph_cur == "countdown":
                return 0, "title", cur, ph_cur, max(1, val_cur)
            prev_sv = st.get("stage_val")
            if prev_sv is not None and int(prev_sv) == int(val_cur):
                return None
            return 0, "days", cur, ph_cur, val_cur
        nxt = (idx + 1) % len(items)
    else:  # celebrate
        if len(items) <= 1 and ph_cur == "celebrate":
            return None
        nxt = (idx + 1) % len(items) if len(items) > 1 else 0
    # Legacy climax priority when countdown_lead_min == 0: last 60 s or first 3 min of fireworks.
    try:
        if -180.0 <= extras.event_seconds_left(items[0], now_dt) <= 60.0:
            nxt = 0
    except Exception:  # noqa: BLE001
        pass
    ev = items[nxt]
    ph, val = _event_phase_at(ev, now_dt)
    next_stage = "celebrate" if ph == "celebrate" else ("days" if ph in ("days", "past") else "title")
    return nxt, next_stage, ev, ph, val


def _event_media_spec(st: dict, items: list[dict], idx: int, now_dt: datetime, lang: str) -> Optional[dict]:
    """Describe the media the next screen in the FSM needs (RAM prefetch + switch share this)."""
    target = _event_next_target(st, items, idx, now_dt)
    if target is None:
        return None
    tidx, stage, ev, phase, val = target
    return _event_target_spec(st, ev, tidx, stage, phase, val, now_dt, lang, len(items) > 1)


def _event_spec_cache_key(spec: dict) -> str:
    ev, cfg = spec["ev"], spec["cfg"]
    if spec["kind"] in ("count_gif", "cont_gif"):
        val_key = f"{spec['val']}:{spec.get('prime_val')}:{spec.get('n_ticks')}:{spec.get('first_delay_ms')}"
    elif spec["kind"] in ("days_gif", "count_png"):
        val_key = str(spec["val"])
    else:
        val_key = ""
    return "|".join(str(x) for x in (
        spec["kind"], spec["idx"], spec["multi"], spec["phase"], val_key,
        ev.get("id"), ev.get("name"), ev.get("date"), ev.get("time"), ev.get("icon"), ev.get("color"),
        cfg.get("font"), cfg.get("color"), cfg.get("duration"), spec["lang"],
    ))


def _gif_event_media(kind: str, filename: str, gif: bytes, **extra) -> dict:
    if kind not in ("count_gif", "cont_gif", "celebrate_gif"):
        try:
            im = Image.open(io.BytesIO(gif))
            n = getattr(im, "n_frames", 1)
            uniq: set[bytes] = set()
            first_rgb: Optional[Image.Image] = None
            for i in range(n):
                im.seek(i)
                fr = im.convert("RGB")
                if i == 0:
                    first_rgb = fr.copy()
                uniq.add(fr.tobytes())
                if len(uniq) > 1:
                    break
            if len(uniq) == 1 and first_rgb is not None:
                png = extras._encode_png(first_rgb)
                png_name = filename.rsplit(".", 1)[0] + ".png"
                return {
                    "kind": "title_png" if kind == "title_gif" else "static_png",
                    "path": "/image", "filename": png_name, "mime": "image/png",
                    "data": png, "params": {"fit": "stretch"},
                    **extra,
                }
        except Exception:  # noqa: BLE001
            pass
    return {
        "kind": kind, "path": "/gif", "filename": filename, "mime": "image/gif",
        "data": gif, "params": {"speed": "600", "raw": "true"},
        **extra,
    }


def _build_event_media_sync(spec: dict) -> dict:
    ev, cfg, kind, lang = spec["ev"], spec["cfg"], spec["kind"], spec["lang"]
    if kind == "title_png":
        png = extras._encode_png(extras.render_event_title_frame(ev, cfg))
        return {"kind": kind, "path": "/image", "filename": "event_title.png",
                "mime": "image/png", "data": png, "params": {"fit": "stretch"},
                "screen_s": float(extras.event_title_duration(ev, cfg))}
    if kind == "title_gif":
        media = extras.build_event_title_only_media(ev, cfg, True, lang, include_sprite=False)
        res = _gif_event_media(kind, "event_title.gif", media["gif"],
                               screen_s=float(media["screen_s"]))
        if res["path"] == "/gif":
            prime_png = extras._encode_png(extras.render_event_title_prime_frame(ev, cfg))
            res["params"]["prime"] = "true"
            res["params"]["prime_b64"] = base64.b64encode(prime_png).decode("ascii")
        return res
    if kind == "celebrate_gif":
        media = extras.build_event_celebrate_media(ev, cfg, lang, include_sprite=False)
        res = _gif_event_media(kind, "event_cel.gif", media["gif"],
                               screen_s=float(media["total_s"]))
        res["params"]["prime"] = "true"
        return res
    if kind in ("cont_gif", "count_gif"):
        start_val = max(1, min(86399, int(spec["val"])))
        prime_val = max(start_val, min(86399, int(spec.get("prime_val") or start_val)))
        default_ticks = (
            extras.plan_event_cont_ticks(start_val)
            if kind == "cont_gif"
            else min(extras.normalize_event_screen_s(cfg.get("duration")), start_val)
        )
        n_ticks = int(spec.get("n_ticks") or default_ticks)
        media = extras.build_event_countdown_media(
            ev, cfg, start_val, n_ticks, lang, hold_tail=True,
            first_delay_ms=spec.get("first_delay_ms"), include_sprite=False,
        )
        fname = "event_cont.gif" if kind == "cont_gif" else "event_count.gif"
        res = _gif_event_media(
            kind, fname, media["gif"],
            screen_s=float(media["screen_s"]),
            n_ticks=int(media["n_ticks"]),
            start_val=int(media["start_val"]),
            prime_val=prime_val,
            end_val=int(media["end_val"]),
        )
        res["params"]["prime"] = "true"
        if prime_val != start_val:
            prime_png = extras._encode_png(extras.render_event_countdown_frame(ev, cfg, prime_val))
            res["params"]["prime_b64"] = base64.b64encode(prime_png).decode("ascii")
        return res
    media = extras.build_event_full_days_media(
        ev, cfg, int(spec["val"]), False, lang,
        hold_tail=bool(spec.get("multi")), include_sprite=False,
    )
    res = _gif_event_media(
        kind, "event.gif", media["gif"],
        screen_s=float(media["screen_s"]),
        title_s=float(media["title_s"]),
        days_s=float(media["days_s"]),
    )
    if res["path"] == "/gif" and media.get("prime_png"):
        res["params"]["prime"] = "true"
        res["params"]["prime_b64"] = base64.b64encode(media["prime_png"]).decode("ascii")
    return res


def _event_cache_put(key: str, media: dict) -> None:
    _event_media_cache[key] = media
    while len(_event_media_cache) > _EVENT_MEDIA_CACHE_MAX:
        _event_media_cache.pop(next(iter(_event_media_cache)))


async def _event_prefetch_worker(key: str, spec: dict, epoch: Optional[int] = None) -> None:
    try:
        media = await asyncio.to_thread(_build_event_media_sync, spec)
    except Exception:  # noqa: BLE001
        return
    if epoch is not None and epoch != _event_cache_epoch:
        return  # language/cache was invalidated while this build was in flight
    _event_cache_put(key, media)


async def _kick_event_prefetch(st: dict, items: list[dict], idx: int, now_dt: datetime,
                               lang: Optional[str] = None) -> None:
    """Render the next screen's media in server RAM only (zero BLE traffic)."""
    global _event_prefetch_task, _event_prefetch_key
    lang = extras.normalize_lang(lang if lang is not None else _ui_lang())
    spec = _event_media_spec(st, items, idx, now_dt, lang)
    if spec is None:
        return
    key = _event_spec_cache_key(spec)
    if key in _event_media_cache:
        return
    task = _event_prefetch_task
    if task is not None and not task.done() and _event_prefetch_key == key:
        return
    if task is not None and not task.done():
        task.cancel()
    _event_prefetch_key = key
    _event_prefetch_task = asyncio.create_task(
        _event_prefetch_worker(key, spec, _event_cache_epoch)
    )
    await asyncio.sleep(0)


async def _get_event_transition_media(spec: dict) -> dict:
    key = _event_spec_cache_key(spec)
    media = _event_media_cache.get(key)
    if media is not None:
        return media
    task = _event_prefetch_task
    if task is not None and _event_prefetch_key == key and not task.done():
        try:
            await asyncio.shield(task)
        except BaseException:  # noqa: BLE001
            pass
        media = _event_media_cache.get(key)
        if media is not None:
            return media
    media = await asyncio.to_thread(_build_event_media_sync, spec)
    _event_cache_put(key, media)
    return media


async def _call_event_media(media: dict) -> float:
    data = media.get("data") or b""
    params = media.get("params") or {}
    t0 = time.perf_counter()
    res = await bridge.call("POST", media["path"],
                            files={"file": (media["filename"], data, media["mime"])},
                            data=params)
    dt = time.perf_counter() - t0
    kind = media.get("kind") or ""
    primed = (
        bool(res.get("primed"))
        if isinstance(res, dict) and "primed" in res
        else (str(params.get("prime") or "").lower() == "true" or len(data) > 3500)
    )
    if not (isinstance(res, dict) and (res.get("cached") or res.get("noop"))):
        _record_event_upload(kind, dt, len(data), primed=primed)
    return dt


async def _upload_event_spec(spec: dict) -> tuple[bool, float, Optional[dict]]:
    """Upload screen media directly via /image or /gif (bridge primes GIFs via SHOW_IMG)."""
    try:
        media = await _get_event_transition_media(spec)
        await _call_event_media(media)
        return True, time.time(), media
    except Exception:  # noqa: BLE001
        return False, 0.0, None


def _event_stage_is_animated_gif(st: dict, ev: dict, stage: str, now_dt: datetime, lang: str) -> bool:
    """True whenever the currently displayed screen uses AC6951C's hardware GIF timer."""
    if stage in ("celebrate", "count", "cont", "days"):
        return True
    if isinstance(st.get("stage_scrolls"), bool):
        return bool(st["stage_scrolls"])
    if stage == "title":
        return extras.event_title_mask(st, ev.get("name") or "").width > extras.W
    return False


def _event_screen_duration(st: dict, ev: dict, idx: int, stage: str, now_dt: datetime, lang: str) -> Optional[float]:
    if stage == "title":
        base = float(extras.event_title_duration(ev, st))
        if not _event_stage_is_animated_gif(st, ev, "title", now_dt, lang):
            sd = st.get("stage_dur")
            if sd is not None:
                try:
                    val = float(sd)
                    if 0 < val <= base:
                        return val
                except (TypeError, ValueError):
                    pass
            return base
        return base + _AC6951C_SHOW_GIF_STARTUP_S
    if stage in ("count", "cont"):
        sd = st.get("stage_dur")
        if sd is not None:
            try:
                val = float(sd)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        if stage == "cont":
            sv = int(st.get("stage_val") or extras.EVENT_CONT_SEGMENT_S)
            return float(extras.plan_event_cont_ticks(sv)) + _AC6951C_SHOW_GIF_STARTUP_S
        return float(extras.normalize_event_screen_s(st.get("duration"))) + _AC6951C_SHOW_GIF_STARTUP_S
    if stage == "days":
        sv = st.get("stage_val")
        if sv is None:
            _ph, sv = extras.event_phase(ev, now_dt)
        sd = st.get("stage_dur")
        full_dur: Optional[float] = None
        if sd is not None:
            try:
                v = float(sd)
                if v > 0:
                    full_dur = v
            except (TypeError, ValueError):
                full_dur = None
        if full_dur is None:
            full_dur = (
                float(extras.event_title_duration(ev, st))
                + float(extras.event_days_screen_duration(ev, st, int(sv), False, lang))
                + _AC6951C_SHOW_GIF_STARTUP_S
            )
        if len(extras.enabled_events(st.get("items") or [])) > 1:
            return full_dur
        # Single enabled >=24h/past event: AC6951C loops the combined GIF autonomously with 0 BLE
        # until the day count changes or the event crosses into <24h countdown / lead window.
        ph_now, val_now = _event_phase_at(ev, now_dt)
        shown = float(st.get("shown_at") or 0.0)
        loop_s = max(1.0, full_dur - _AC6951C_SHOW_GIF_STARTUP_S)
        now_wall = time.time()

        def _aligned_pass_dur() -> float:
            if shown <= 0:
                return full_dur
            elapsed_play = max(0.0, (now_wall - shown) - _AC6951C_SHOW_GIF_STARTUP_S - 0.35)
            passes = max(1, int(math.ceil(max(0.01, elapsed_play) / loop_s)))
            return _AC6951C_SHOW_GIF_STARTUP_S + passes * loop_s

        if ph_now not in ("days", "past") or int(val_now) != int(sv):
            return _aligned_pass_dur()
        if ph_now == "days":
            try:
                ds_now = extras.event_seconds_left(ev, now_dt)
                lead_s = float(extras.normalize_event_countdown_lead_min(st.get("countdown_lead_min"))) * 60.0
                next_change_s = min(
                    max(0.0, ds_now - float(int(val_now) * 86400)),
                    max(0.0, ds_now - lead_s) if lead_s > 0 else 1e9,
                )
                if next_change_s <= loop_s + 2.0:
                    return _aligned_pass_dur()
            except Exception:  # noqa: BLE001
                pass
        return None
    if stage == "celebrate":
        ph_now, _ = _event_phase_at(ev, now_dt)
        if ph_now != "celebrate":
            return 14.5 + _AC6951C_SHOW_GIF_STARTUP_S
        if len(extras.enabled_events(st.get("items") or [])) <= 1:
            return None
        try:
            ds_now = extras.event_seconds_left(ev, now_dt)
            if -180.0 <= ds_now <= _EVENT_TARGET_EPS:
                # Climax window (first 3 minutes after 00:00:00): zero BLE traffic, hardware loops fireworks.
                return None
        except Exception:  # noqa: BLE001
            pass
        return 14.5 + _AC6951C_SHOW_GIF_STARTUP_S
    return None


def _event_apply_screen(cur: dict, spec: dict, now_after: float,
                        media: Optional[dict] = None) -> None:
    cur["idx"] = spec["idx"]
    cur["sub_stage"] = spec["sub_stage"]
    cur["event_id"] = str(spec["ev"].get("id") or "")
    cur["cont_event_id"] = (
        str(spec["ev"].get("id") or "") if spec["sub_stage"] == "cont" else ""
    )
    cur["stage_scrolls"] = bool(spec.get("scrolls"))
    cur["last_key"] = spec["last_key"]
    cur["last_try_key"] = spec["last_key"]
    cur["last_push"] = now_after
    cur["shown_at"] = now_after
    cur["last_attempt"] = now_after
    cur["was_connected"] = True
    cur["cd_next_at"] = 0.0
    stage_dur: Optional[float] = None
    if spec["sub_stage"] in ("count", "cont"):
        if isinstance(media, dict) and media.get("screen_s"):
            logical_s = float(media["screen_s"])
        else:
            nt = max(1, int(spec.get("n_ticks") or 1))
            fms = int(spec.get("first_delay_ms") or 1000)
            logical_s = fms / 1000.0 + max(0, nt - 1) * 1.0
        stage_dur = logical_s + _AC6951C_SHOW_GIF_STARTUP_S
        n_ticks = int((media or {}).get("n_ticks") or spec.get("n_ticks") or 1)
        end_val = int((media or {}).get("end_val") or max(1, int(spec["val"]) - n_ticks + 1))
        cur["cd_ticks"] = n_ticks
        cur["last_cd_val"] = int(spec["val"])
        cur["stage_val"] = int(spec["val"])
        cur["cont_end_val"] = end_val
    elif spec["sub_stage"] == "days":
        if isinstance(media, dict) and media.get("screen_s"):
            logical_s = float(media["screen_s"])
        else:
            logical_s = (
                float(extras.event_title_duration(spec["ev"], cur))
                + float(extras.event_days_screen_duration(spec["ev"], cur, int(spec["val"]), False, spec["lang"]))
            )
        stage_dur = logical_s + _AC6951C_SHOW_GIF_STARTUP_S
        cur["cd_ticks"] = 0
        cur["last_cd_val"] = -1
        cur["stage_val"] = int(spec["val"])
        cur["cont_end_val"] = 0
    else:
        if spec["sub_stage"] == "title" and not spec.get("scrolls") and spec.get("phase") == "countdown":
            base = float(extras.event_title_duration(spec["ev"], cur))
            try:
                ds = extras.event_seconds_left(spec["ev"], _now_local())
                if 0.0 < ds < base:
                    stage_dur = max(0.05, float(ds))
            except Exception:  # noqa: BLE001
                pass
        cur["cd_ticks"] = 0
        cur["last_cd_val"] = -1
        cur["stage_val"] = None
        cur["cont_end_val"] = 0
    cur["stage_dur"] = stage_dur
    extras.save_events(cur)


def _event_boundary_local_dt(shown: float, dur: float, now: float, now_dt: datetime) -> datetime:
    """Exact local datetime corresponding to wall-clock `shown + dur` (stable across ticks)."""
    offset = (shown + float(dur)) - now
    if offset < -0.75:
        return now_dt
    return now_dt + timedelta(seconds=offset)


def _event_switch_schedule(
    st: dict, ev: dict, stage: str, shown: float, dur: float,
    now: float, now_dt: datetime, lang: str,
) -> tuple[float, datetime]:
    """Return (start_at_wall, start_at_local_dt) when the next BLE upload should begin."""
    boundary = shown + float(dur)
    if _event_stage_is_animated_gif(st, ev, stage, now_dt, lang):
        return boundary, _event_boundary_local_dt(shown, float(dur), now, now_dt)
    lead = _event_upload_lead("title_png")
    start_at = max(boundary - lead, shown)
    return start_at, _event_boundary_local_dt(shown, start_at - shown, now, now_dt)


async def _kick_prefetch_after_switch(cur: dict, lang: str) -> None:
    """Start RAM-only background build of the next screen as soon as a screen becomes current."""
    evs = extras.enabled_events(cur.get("items") or [])
    if not evs:
        return
    now = time.time()
    now_dt = _now_local()
    items = extras.sorted_events(evs, now_dt)
    if not items:
        return
    idx = _event_resolve_idx(cur, items)
    stage = cur.get("sub_stage") if cur.get("sub_stage") in ("title", "count", "days", "celebrate", "cont") else "title"
    dur = _event_screen_duration(cur, items[idx], idx, stage, now_dt, lang)
    if dur is None:
        return
    shown = float(cur.get("shown_at") or now)
    _start_at, target_dt = _event_switch_schedule(cur, items[idx], stage, shown, float(dur), now, now_dt, lang)
    items_t = extras.sorted_events(evs, target_dt) or items
    idx_t = _event_resolve_idx(cur, items_t, idx)
    await _kick_event_prefetch(cur, items_t, idx_t, target_dt, lang)


async def _event_transition_send(require_idx: Optional[int] = None,
                                 target_dt: Optional[datetime] = None) -> bool:
    """Upload the RAM-prefetched next screen directly and atomically advance FSM state."""
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    async with _events_lock:
        now_local = _now_local()
        st = _sync_yearly_events_now(extras.load_events(), now_local)
        if not st.get("active"):
            return False
        en_items = extras.enabled_events(st.get("items") or [])
        items_now = extras.sorted_events(en_items, now_local)
        if not items_now:
            return False
        cur_idx = _event_resolve_idx(st, items_now)
        if require_idx is not None and cur_idx != require_idx:
            return False
        dt = target_dt or now_local
        items = extras.sorted_events(en_items, dt)
        if not items:
            return False
        idx = _event_resolve_idx(st, items, cur_idx)
        lang = _ui_lang()
        spec = _event_media_spec(st, items, idx, dt, lang)
        if spec is None:
            return False
        ok_up, _land, media = await _upload_event_spec(spec)
        if not ok_up:
            return False
        now_after = time.time()
        cur = extras.load_events()
        if not cur.get("active") or not extras.enabled_events(cur.get("items") or []):
            return False
        if (str(cur.get("sub_stage") or "") != str(st.get("sub_stage") or "")
                or str(cur.get("last_key") or "") != str(st.get("last_key") or "")
                or int(cur.get("idx") or 0) != int(st.get("idx") or 0)):
            return False
        _event_apply_screen(cur, spec, now_after, media=media)
        await _kick_prefetch_after_switch(cur, lang)
        return True


async def _event_start_screen_locked() -> bool:
    """Start the initial screen while _events_lock is held: continuous countdown in window,
    combined `Title -> Icon & N days` GIF for >=24h/past events, or title/fireworks."""
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    now_dt = _now_local()
    st = _sync_yearly_events_now(extras.load_events(), now_dt)
    if not st.get("active"):
        return False
    en_items = extras.enabled_events(st.get("items") or [])
    items = extras.sorted_events(en_items, now_dt)
    if not items:
        return False
    choice = extras.event_continuous_choice(items, now_dt, st)
    if choice is not None:
        idx, ev, cds = choice
        if cds <= _EVENT_TARGET_EPS:
            ph, val, stage = "celebrate", 0, "celebrate"
        else:
            ph, val, stage = "countdown", max(1, min(86399, int(math.ceil(cds)))), "cont"
    else:
        idx = _event_resolve_idx(st, items)
        ev = items[idx]
        ph, val = _event_phase_at(ev, now_dt)
        stage = (
            "celebrate" if ph == "celebrate"
            else ("days" if ph in ("days", "past") else "title")
        )
    if (int(st.get("idx") or 0) != idx
            or str(st.get("event_id") or "") != str(ev.get("id") or "")
            or stage == "cont"):
        st["idx"] = idx
        st["event_id"] = str(ev.get("id") or "")
        st["cont_event_id"] = str(ev.get("id") or "") if stage == "cont" else ""
        st["cont_end_val"] = 0
        extras.save_events(st)
    spec = _event_target_spec(st, ev, idx, stage, ph, val, now_dt, _ui_lang(), len(items) > 1)
    ok_up, _land, media = await _upload_event_spec(spec)
    if not ok_up:
        return False
    now_after = time.time()
    cur = extras.load_events()
    if not cur.get("active") or not extras.enabled_events(cur.get("items") or []):
        return False
    if int(cur.get("idx") or 0) != idx or str(cur.get("event_id") or "") != str(ev.get("id") or ""):
        return False
    _event_apply_screen(cur, spec, now_after, media=media)
    await _kick_prefetch_after_switch(cur, _ui_lang())
    return True


async def _event_start_screen() -> bool:
    """Acquire _events_lock and start the initial Events screen."""
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    async with _events_lock:
        return await _event_start_screen_locked()


async def _push_events(force: bool = False) -> bool:
    global _event_last_yearly_sync
    now = time.time()
    now_dt = _now_local()
    st = _sync_yearly_events_now(extras.load_events(), now_dt)
    _event_last_yearly_sync = now
    if _splash_active():
        return False
    if not st.get("active"):
        return False
    en_items = extras.enabled_events(st.get("items") or [])
    if not en_items:
        st["active"] = False
        extras.save_events(st)
        _reset_event_prefetch_cache()
        return False
    items = extras.sorted_events(en_items, now_dt)
    if not items:
        return False
    idx = _event_resolve_idx(st, items)
    stage = st.get("sub_stage") if st.get("sub_stage") in ("title", "count", "days", "celebrate", "cont") else "title"
    lang = _ui_lang()
    if stage == "cont":
        cont_id = str(st.get("cont_event_id") or st.get("event_id") or "")
        if cont_id:
            found = next((i for i, e in enumerate(items)
                          if str(e.get("id") or "") == cont_id), None)
            if found is not None:
                idx = found
                if int(st.get("idx") or 0) != found:
                    st["idx"] = found
                    st["event_id"] = cont_id
                    extras.save_events(st)
    lead_min = extras.normalize_event_countdown_lead_min(st.get("countdown_lead_min"))
    cont_choice = extras.event_continuous_choice(items, now_dt, st) if lead_min > 0 else None
    if cont_choice is not None:
        cidx, cev, cds = cont_choice
        cev_id = str(cev.get("id") or "")
        shown_now = float(st.get("shown_at") or 0.0)
        already = (stage == "cont" and str(st.get("cont_event_id") or "") == cev_id
                   and shown_now > 0 and bool(str(st.get("last_key") or "")))
        if not already and stage != "celebrate":
            do_reset = True
            if stage == "cont":
                # A finished countdown must switch to its own fireworks at 00:00:00 first.
                try:
                    cph, _cv = _event_phase_at(items[idx], now_dt)
                except Exception:  # noqa: BLE001
                    cph = "past"
                if cph != "countdown":
                    do_reset = False
            elif (not force and shown_now > 0 and cds > 15.0
                  and _event_stage_is_animated_gif(st, items[idx], stage, now_dt, lang)):
                # Do not freeze an active GIF (scrolling title/days or short count_gif) mid-playback;
                # _event_next_target switches straight into continuous countdown when it finishes.
                do_reset = False
            if do_reset:
                st["idx"] = cidx
                st["event_id"] = cev_id
                st["cont_event_id"] = cev_id
                st["cont_end_val"] = 0
                st["sub_stage"] = ""
                st["shown_at"] = 0.0
                st["cd_ticks"] = 0
                st["last_cd_val"] = -1
                st["last_key"] = ""
                st["last_attempt"] = 0.0
                st["cd_next_at"] = 0.0
                st["stage_val"] = None
                st["stage_dur"] = None
                st["stage_scrolls"] = False
                extras.save_events(st)
                return await _event_start_screen()
    else:
        # Legacy climax pin (countdown_lead_min == 0 / post-00:00 climax): last 60 s of
        # countdown and first 3 min of fireworks keep priority on items[0].
        ds_top = extras.event_seconds_left(items[0], now_dt)
        if -180.0 <= ds_top <= 60.0 and idx != 0:
            shown_now = float(st.get("shown_at") or 0.0)
            if not (not force and shown_now > 0 and ds_top > 15.0
                    and _event_stage_is_animated_gif(st, items[idx], stage, now_dt, lang)):
                idx = 0
                st["idx"] = 0
                st["sub_stage"] = "title"
                st["event_id"] = str(items[0].get("id") or "")
                st["cont_event_id"] = ""
                st["cont_end_val"] = 0
                st["shown_at"] = 0.0
                st["cd_ticks"] = 0
                st["last_cd_val"] = -1
                st["last_key"] = ""
                st["cd_next_at"] = 0.0
                st["stage_val"] = None
                st["stage_dur"] = None
                st["stage_scrolls"] = False
                extras.save_events(st)

    ev = items[idx]
    shown = float(st.get("shown_at") or 0)
    stage = st.get("sub_stage") if st.get("sub_stage") in ("title", "count", "days", "celebrate", "cont") else "title"
    last_key = str(st.get("last_key") or "")

    # No active screen yet (start / events show / playlist events step / saved settings).
    if force or shown <= 0 or not last_key:
        return await _event_start_screen()

    # ---- Strict screen FSM: compute current screen duration and its exact boundary.
    dur = _event_screen_duration(st, ev, idx, stage, now_dt, lang)
    if dur is None:
        return False
    start_at, predicted_local = _event_switch_schedule(st, ev, stage, shown, float(dur), now, now_dt, lang)
    items_pred = extras.sorted_events(en_items, predicted_local) or items
    idx_pred = _event_resolve_idx(st, items_pred, idx)

    if stage in ("count", "days", "celebrate", "cont") and _playlist_events_cycle_complete(
            now, now_dt, est=st):
        # Playlist events step: the current event's full screen cycle is complete.
        # Do not rotate to the next event or pre-render another title; yield to Playlist.
        return False

    # Pre-render the next screen's media in server RAM while the current screen plays (0 BLE).
    await _kick_event_prefetch(st, items_pred, idx_pred, predicted_local, lang)

    next_spec = _event_media_spec(st, items_pred, idx_pred, predicted_local, lang)
    if next_spec is None:
        return False
    if now >= start_at - 0.001:
        return await _event_transition_send(require_idx=idx, target_dt=predicted_local)
    return False


async def _push_finance(force: bool = False) -> bool:
    if _splash_active():
        return False
    st = extras.load_finance()
    if not st.get("active"):
        return False
    items = [it for it in st.get("items") or [] if it.get("enabled")]
    if not items:
        return False
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return False
    if not bst.get("connected"):
        return False
    now = time.time()
    rotate_early = max(2, int(st.get("rotate_s", 5)))
    started_early = float(st.get("started_at") or 0)
    if (_playlist_auto_step_ctx("finance") is not None
            and _playlist_finance_screen_complete(now, fst=st)):
        # Playlist finance step: current card played its full screen; yield to Playlist
        # instead of uploading the next card right at the boundary.
        return False
    cache = st.get("cache") or {}
    ttl = max(60, int(st.get("refresh_min", 10)) * 60)
    need_fetch = force or not cache.get("rates") or now - float(cache.get("fetched_at") or 0) >= ttl
    if need_fetch and (force or now - float(st.get("last_fetch") or 0) >= 5):
        st["last_fetch"] = now
        extras.save_finance(st)
        try:
            rates, stale = await extras.finance_rates(st, force=force)
        except Exception:  # noqa: BLE001
            rates, stale = cache.get("rates") or {}, True
    else:
        rates = cache.get("rates") or {}
        stale = need_fetch or not cache.get("rates")
    if not rates:
        return False
    rotate = rotate_early
    started = started_early
    if started <= 0:
        started = now
        st["started_at"] = now
        extras.save_finance(st)
    idx = int(max(0.0, now - started) // rotate) % len(items)
    item = items[idx]
    r = rates.get(item["code"]) or {}
    price, change = r.get("price"), r.get("change")
    if price is None:
        return False
    key = f"{idx}|{item['code']}|{price}|{change}|{stale}|{len(items)}"
    if not force and key == st.get("last_key"):
        return False
    if not force and now - float(st.get("last_attempt", 0)) < 0.5:
        return False
    st["last_attempt"] = now
    extras.save_finance(st)
    async with _finance_lock:
        try:
            media = await asyncio.to_thread(extras.build_finance_media, item, price, change, stale)
            if media.get("scrolls"):
                await bridge.call("POST", "/gif",
                                  files={"file": ("finance.gif", media["gif"], "image/gif")},
                                  data={"speed": "600", "raw": "true"})
            else:
                img = await asyncio.to_thread(extras.render_finance_frame, item, price, change, stale)
                png = await asyncio.to_thread(extras._encode_png, img)
                await bridge.call("POST", "/image",
                                  files={"file": ("finance.png", png, "image/png")},
                                  data={"fit": "stretch"})
        except Exception:  # noqa: BLE001
            return False
        st = extras.load_finance()
        if not st.get("active"):
            return False
        st["last_key"] = key
        st["last_push"] = time.time()
        st["was_connected"] = True
        extras.save_finance(st)
        return True


async def _run_reminder_overlay(item: dict, gen: int) -> None:
    global _reminder_active
    rst = extras.load_reminders()
    media = await asyncio.to_thread(extras.build_reminder_media, item, rst.get("font", kfonts.DEFAULT_FONT))
    duration = max(5, min(300, int(media.get("duration", 45))))
    try:
        try:
            await bridge.call("POST", "/gif",
                              files={"file": ("reminder.gif", media["gif"], "image/gif")},
                              data={"speed": "600", "raw": "true"})
        except bridge.BridgeError:
            pass
        await asyncio.sleep(duration)
    finally:
        _reminder_active = None
        if _splash_gen == gen:
            _splash_until = 0.0
            try:
                await _restore_last_content(immediate=True)
            except Exception:  # noqa: BLE001
                pass


async def _check_reminders() -> None:
    global _reminder_task, _reminder_active
    if _splash_active() or _alarm_holding:
        return
    if _reminder_task is not None and not _reminder_task.done():
        return
    st = extras.load_reminders()
    now = _now_local()
    due = [it for it in st.get("items") or [] if extras.reminder_due(it, now)]
    if not due:
        return
    try:
        bst = await bridge.status()
    except bridge.BridgeError:
        return
    if not bst.get("connected"):
        return
    item = due[0]
    slot = extras.reminder_slot(item, now)
    key = slot.strftime("%Y-%m-%d %H:%M") if slot else now.strftime("%Y-%m-%d %H:%M")
    item["last_fired"] = key
    extras.save_reminders(st)
    duration = max(5, min(300, int(item.get("duration", 45))))
    gen = _start_overlay(duration + 20.0)
    _reminder_active = {"id": item["id"], "text": item["text"], "until": time.time() + duration}
    _reminder_task = asyncio.create_task(_run_reminder_overlay(item, gen))


# ---- playlist orchestration

def _text_scroll_cycle_info(text: str, speed: int, effect: str = "auto",
                            res: Optional[dict] = None) -> tuple[bool, float]:
    """Return (is_scrolling, one_full_pass_seconds) for a text screen."""
    txt = str(text or "").strip()
    if not txt:
        return False, 0.0
    tw = kfonts.render_strip_mask(txt, size=kfonts.FIXED_FONT_SIZE, panel_h=extras.H).width
    spd = max(0, min(100, int(speed)))
    eff = str(effect or "auto").strip().lower()
    scrolls = spd > 0 and (eff in ("scroll_left", "scroll_right") or (eff == "auto" and tw > extras.W))
    if not scrolls:
        return False, 0.0
    if isinstance(res, dict):
        if res.get("cycle_s") is not None:
            try:
                cyc = float(res["cycle_s"])
                if cyc > 0.2:
                    return True, cyc
            except (TypeError, ValueError):
                pass
        if res.get("frames") and res.get("interval"):
            try:
                cyc = float(res["frames"]) * float(res["interval"]) / 1000.0
                if cyc > 0.2:
                    return True, cyc
            except (TypeError, ValueError):
                pass
    pps = 2.0 + 0.48 * max(1.0, min(100.0, float(spd)))
    return True, float(extras.W + tw) / pps


def _events_priority_window_active(est: Optional[dict] = None,
                                   now_dt: Optional[datetime] = None) -> tuple[bool, float]:
    """True when an enabled event is inside its continuous countdown window (countdown_lead_min > 0)
    or inside the first 3 minutes of celebration climax (-180 <= seconds_left <= 0)."""
    now_dt = now_dt or _now_local()
    est = _sync_yearly_events_now(est, now_dt)
    items = extras.enabled_events(est.get("items") or [])
    if not items:
        return False, 1e9
    choice = extras.event_continuous_choice(items, now_dt, est)
    if choice is not None:
        return True, float(choice[2])
    lead_min = extras.normalize_event_countdown_lead_min(est.get("countdown_lead_min"))
    if lead_min > 0 or bool(est.get("active")):
        for ev in items:
            if not isinstance(ev, dict):
                continue
            try:
                ds = extras.event_seconds_left(ev, now_dt)
            except Exception:  # noqa: BLE001
                continue
            if -180.0 <= ds <= _EVENT_TARGET_EPS:
                return True, 0.0
    return False, 1e9


def _playlist_step_runnable(step: dict, now_dt: Optional[datetime] = None) -> bool:
    """False when a step has nothing enabled to show (e.g. 0 enabled events/sensors/finance)."""
    if not isinstance(step, dict):
        return False
    typ = step.get("type")
    if typ == "events":
        est = _sync_yearly_events_now(now_dt=now_dt)
        return len(extras.enabled_events(est.get("items") or [])) > 0
    if typ == "sensors":
        sst = ha_mqtt.load_sensors()
        return any(c.get("enabled") for c in (sst.get("cards") or []))
    if typ == "finance":
        fst = extras.load_finance()
        return any(it.get("enabled") for it in (fst.get("items") or []))
    return True


def _playlist_pick_next_step(steps: list[dict], start_idx: int,
                             now_dt: Optional[datetime] = None) -> Optional[int]:
    """Pick the first runnable step starting at `start_idx`, wrapping once across `steps`."""
    n = len(steps or [])
    if n <= 0:
        return None
    base = int(start_idx) % n
    for off in range(n):
        cand = (base + off) % n
        if _playlist_step_runnable(steps[cand], now_dt):
            return cand
    return None


def _playlist_auto_step_ctx(step_type: str, pl: Optional[dict] = None) -> Optional[dict]:
    """Return context when an active multi-step Playlist is on an auto-duration step type."""
    pl = pl if isinstance(pl, dict) else extras.load_playlist()
    if not pl.get("active"):
        return None
    steps = pl.get("steps") or []
    # A single-step Playlist behaves like the standalone mode (events/sensors/finance rotate
    # all their enabled items internally instead of switching Playlist steps).
    if len(steps) <= 1:
        return None
    try:
        cur = int(pl.get("current", 0)) % len(steps)
    except (TypeError, ValueError):
        cur = 0
    step = steps[cur]
    if not isinstance(step, dict) or step.get("type") != step_type:
        return None
    try:
        started = float(pl.get("step_started_at") or 0.0)
    except (TypeError, ValueError):
        started = 0.0
    return {"pl": pl, "step": step, "started": started, "cur": cur}


def _playlist_events_step_ctx(pl: Optional[dict] = None) -> Optional[dict]:
    """Return context when an active multi-step Playlist is currently on an 'events' step."""
    return _playlist_auto_step_ctx("events", pl)


def _playlist_card_screen_complete(now: float, anchor: float, rotate_s: float) -> bool:
    """True after the current card has played one full screen interval (never cut midway)."""
    if anchor <= 0 or rotate_s <= 0:
        return True
    return float(now) >= (float(anchor) + float(rotate_s) - 0.001)


def _playlist_sensors_screen_complete(now: Optional[float] = None,
                                      sst: Optional[dict] = None) -> bool:
    """Sensors Playlist step completes after the current sensor card's full rotate_s screen."""
    ctx = _playlist_auto_step_ctx("sensors")
    if ctx is None:
        return False
    now_val = time.time() if now is None else float(now)
    sst = sst if isinstance(sst, dict) else ha_mqtt.load_sensors()
    cards = [c for c in (sst.get("cards") or []) if c.get("enabled")]
    if not sst.get("active") or not cards:
        return True
    rotate = float(max(3, min(60, int(sst.get("rotate_s") or 6))))
    anchor = float(sst.get("started_at") or ctx.get("started") or 0.0)
    return _playlist_card_screen_complete(now_val, anchor, rotate)


def _playlist_finance_screen_complete(now: Optional[float] = None,
                                      fst: Optional[dict] = None) -> bool:
    """Finance Playlist step completes after the current card's full rotate_s screen."""
    ctx = _playlist_auto_step_ctx("finance")
    if ctx is None:
        return False
    now_val = time.time() if now is None else float(now)
    fst = fst if isinstance(fst, dict) else extras.load_finance()
    items = [it for it in (fst.get("items") or []) if it.get("enabled")]
    if not fst.get("active") or not items:
        return True
    rotate = float(max(2, min(60, int(fst.get("rotate_s", 5) or 5))))
    anchor = float(fst.get("started_at") or ctx.get("started") or 0.0)
    return _playlist_card_screen_complete(now_val, anchor, rotate)


def _playlist_events_cycle_complete(now: Optional[float] = None,
                                    now_dt: Optional[datetime] = None,
                                    est: Optional[dict] = None) -> bool:
    """True when the Events FSM has played the current event's full cycle in a Playlist step.

    The Playlist step has NO duration of its own: completion is signalled solely by the
    Events FSM completing the current event's screen cycle (title + count/days, full
    combined title+days GIF, or a full celebrate pass). countdown_lead_min priority keeps
    Events pinned through the continuous countdown and fireworks window.
    """
    ctx = _playlist_events_step_ctx()
    if ctx is None:
        return False
    now_val = time.time() if now is None else float(now)
    now_dt = now_dt or _now_local()
    prio, _ds = _events_priority_window_active(now_dt=now_dt)
    if prio:
        return False
    est = est if isinstance(est, dict) else _sync_yearly_events_now(now_dt=now_dt)
    en_items = extras.enabled_events(est.get("items") or [])
    if not est.get("active") or not en_items:
        return True
    shown = float(est.get("shown_at") or 0.0)
    last_key = str(est.get("last_key") or "")
    started = float(ctx.get("started") or 0.0)
    if shown <= 0 or not last_key:
        # Panel disconnected / first screen never uploaded: do not hang the Playlist.
        return (not bool(est.get("was_connected"))) and started > 0 and (now_val - started) >= 1.0
    stage = str(est.get("sub_stage") or "title")
    if stage in ("title", "cont"):
        # Never cut a title mid-scroll or leave a title without showing its count/days screen.
        return False
    items = extras.sorted_events(en_items, now_dt)
    if not items:
        return True
    idx = _event_resolve_idx(est, items)
    ev = items[idx]
    lang = _ui_lang()
    if stage in ("count", "days"):
        try:
            sd = float(est.get("stage_dur") or 0.0)
        except (TypeError, ValueError):
            sd = 0.0
        if sd > 0:
            # stage_dur stores the full logical screen duration (+ AC6951C startup for GIFs),
            # so one complete pass (including a single >=24h combined GIF) finishes here.
            return now_val >= (shown + sd - 0.001)
        s_dur = _event_screen_duration(est, ev, idx, stage, now_dt, lang)
        if s_dur is not None:
            return now_val >= (shown + float(s_dur) - 0.001)
        full_dur = float(_event_total_s(ev, est))
        return now_val >= (shown + full_dur - 0.001)
    if stage == "celebrate":
        s_dur = _event_screen_duration(est, ev, idx, "celebrate", now_dt, lang)
        req_s = float(s_dur if s_dur is not None else 14.5)
        return now_val >= (shown + req_s - 0.001)
    return True


def _aligned_screen_done(anchor: float, period_s: float, min_end: float,
                         now: float, max_extra_s: float = 15.0) -> bool:
    if period_s <= 0.2 or anchor <= 0:
        return True
    k = max(1, int(math.ceil(max(0.01, (min_end - anchor) - 0.15) / period_s)))
    boundary = min(min_end + max_extra_s, anchor + k * period_s)
    return now >= boundary - 0.001


def _playlist_step_can_finish(step: dict, started: float, now: float, now_dt: datetime) -> bool:
    """Enforce 'do not start the next step until the current screen/scroll finishes'."""
    typ = step.get("type")
    if typ == "events":
        return _playlist_events_cycle_complete(now=now, now_dt=now_dt)
    if typ == "sensors":
        return _playlist_sensors_screen_complete(now=now)
    if typ == "finance":
        return _playlist_finance_screen_complete(now=now)

    dur = float(int(step.get("duration") or 0))
    min_end = started + dur

    if typ == "text":
        if bool(_playlist_text_state.get("scrolls")):
            cyc = float(_playlist_text_state.get("cycle_s") or 0.0)
            t0 = float(_playlist_text_state.get("started_at") or started)
            if cyc > 0.2:
                passes = max(1, int(math.ceil(max(0.01, (min_end - t0) - 0.15) / cyc)))
                return now >= (t0 + passes * cyc - 0.001)
        return True

    if typ == "weather":
        wst = weather.load_state()
        sec = float(weather.clamp_screen_sec(wst.get("screen_sec")))
        return _aligned_screen_done(float(wst.get("last_push") or started), sec, min_end, now, 15.0)

    if typ == "astro":
        ast = astro.load_state()
        sec = float(astro.clamp_screen_sec(ast.get("screen_sec")))
        return _aligned_screen_done(float(ast.get("last_push") or started), sec, min_end, now, 15.0)

    if typ == "eco":
        ecst = eco.load_state()
        sec = float(eco.SCREEN_FRAMES * eco.FRAME_MS / 1000.0)
        return _aligned_screen_done(float(ecst.get("last_push") or started), sec, min_end, now, 15.0)

    if typ == "sensors":
        sst = ha_mqtt.load_sensors()
        cards = [c for c in (sst.get("cards") or []) if c.get("enabled")]
        if not cards:
            return True
        rot = float(max(3, min(60, int(sst.get("rotate_s") or 6))))
        return _aligned_screen_done(float(sst.get("started_at") or started), rot, min_end, now, 60.0)

    if typ == "finance":
        fst = extras.load_finance()
        fitems = [it for it in (fst.get("items") or []) if it.get("enabled")]
        if not fitems:
            return True
        rot = float(max(2, int(fst.get("rotate_s", 5))))
        return _aligned_screen_done(float(fst.get("started_at") or started), rot, min_end, now, 30.0)

    return True


async def _playlist_activate(step: dict, force: bool = False, ignore_gate: bool = False) -> None:
    global _playlist_text_state, _playlist_is_active_fast
    if not ignore_gate and (_splash_active() or _alarm_holding):
        return
    _playlist_is_active_fast = True
    typ = step.get("type")
    prev_ps = _load_panel_state()
    _clock_off()
    _weather_off()
    _astro_off()
    _eco_off()
    _sensors_off()
    _events_off()
    _finance_off()
    _scene_off()
    _preset_off()
    _timer_off()
    _stop_stream()
    _stop_text_loop()
    _playlist_text_state = {"started_at": 0.0, "scrolls": False, "cycle_s": 0.0, "text": ""}
    _cancel_once_task()
    _cancel_restore_task()
    now = time.time()
    if typ == "clock":
        # Use the style/colour/24h chosen in the «Часы» tab (saved in clock.json), not defaults.
        clk_saved = _load_clock()
        saved_style = clk_saved.get("style") if clk_saved.get("style") in clocks.CLOCK_IDS else "secondsbar"
        saved_color = str(clk_saved.get("color") or "00ff88").lstrip("#")[:6]
        saved_h24 = bool(clk_saved.get("h24", True))
        style = step.get("clock_style") if step.get("clock_style") in clocks.CLOCK_IDS else saved_style
        color = str(step.get("clock_color") or saved_color).lstrip("#")[:6]
        h24 = bool(step.get("clock_h24", saved_h24))
        _save_clock({"enabled": True, "style": style, "color": color, "h24": h24,
                     "last_push": 0, "last_key": "", "last_attempt": 0})
        _save_panel_state({"kind": "clock", "style": style, "color": color, "h24": h24})
        await _push_clock(force=True)
    elif typ == "text":
        saved_payload = (prev_ps.get("payload") or {}) if isinstance(prev_ps, dict) and prev_ps.get("kind") == "text" else {}
        txt = str(step.get("text") or saved_payload.get("text") or "kLed").strip() or "kLed"
        color = str(step.get("color") or saved_payload.get("color") or "ffb020").lstrip("#")[:6] or "ffb020"
        speed = (
            max(0, min(100, int(step["speed"])))
            if step.get("speed") is not None
            else int(saved_payload.get("speed") if saved_payload.get("speed") is not None else _load_settings().get("speed", 25))
        )
        rainbow = bool(step["rainbow"]) if "rainbow" in step else bool(saved_payload.get("rainbow", False))
        effect = str(step.get("effect") or saved_payload.get("effect") or "auto")
        req = TextReq(text=txt, color=color, speed=speed, rainbow=rainbow, effect=effect, once=False)
        res = None
        try:
            res = await _deliver_text(req)
        except Exception:  # noqa: BLE001
            pass
        t_after = time.time()
        scrolls, cycle_s = _text_scroll_cycle_info(txt, speed, effect, res if isinstance(res, dict) else None)
        _playlist_text_state = {"started_at": t_after, "scrolls": scrolls, "cycle_s": cycle_s, "text": txt}
        _save_panel_state({"kind": "text", "payload": req.model_dump()})
    elif typ == "weather":
        st = weather.load_state()
        st["active"] = True
        st["last_key"] = ""
        st["last_attempt"] = 0
        weather.save_state(st)
        _save_panel_state({"kind": "weather"})
        await _push_weather(force=True)
    elif typ == "astro":
        st = astro.load_state()
        st["active"] = True
        st["last_key"] = ""
        st["last_attempt"] = 0
        astro.save_state(st)
        _save_panel_state({"kind": "astro"})
        await _push_astro(force=True)
    elif typ == "eco":
        st = eco.load_state()
        st["active"] = True
        st["last_key"] = ""
        st["last_attempt"] = 0
        eco.save_state(st)
        _save_panel_state({"kind": "eco"})
        await _push_eco(force=True)
    elif typ == "sensors":
        st = ha_mqtt.load_sensors()
        st["active"] = True
        st["started_at"] = now
        st["last_key"] = ""
        st["last_attempt"] = 0
        ha_mqtt.save_sensors(st)
        _save_panel_state({"kind": "sensors"})
        await _push_sensors(force=True)
    elif typ == "events":
        st = _sync_yearly_events_now()
        en_items = extras.enabled_events(st.get("items") or [])
        n_ev = len(en_items)
        if n_ev <= 0:
            st["active"] = False
            extras.save_events(st)
            return
        st["active"] = True
        st["started_at"] = now
        st["idx"] = int(st.get("idx") or 0) % n_ev
        st["sub_stage"] = "title"
        st["event_id"] = ""
        st["cont_event_id"] = ""
        st["cont_end_val"] = 0
        st["shown_at"] = 0.0
        st["cd_ticks"] = 0
        st["last_cd_val"] = -1
        st["last_key"] = ""
        st["last_attempt"] = 0
        st["cd_next_at"] = 0.0
        st["stage_val"] = None
        st["stage_dur"] = None
        st["stage_scrolls"] = False
        st["was_connected"] = False
        extras.save_events(st)
        _save_panel_state({"kind": "events"})
        await _push_events(force=True)
    elif typ == "finance":
        st = extras.load_finance()
        st["active"] = True
        st["started_at"] = now
        st["last_key"] = ""
        st["last_attempt"] = 0
        extras.save_finance(st)
        _save_panel_state({"kind": "finance"})
        await _push_finance(force=True)
    elif typ == "scene":
        sid = str(step.get("id") or "storm")
        if sid not in presets.PRESET_IDS:
            sid = "storm"
        spd = int(_load_settings().get("speed", 25))
        if sid in presets.DYNAMIC:
            seed = random.randrange(1, 1 << 30)
            try:
                info = await _send_scene(sid, spd, seed)
                _save_scene({"active": True, "id": sid, "speed": spd, "seed": seed, "dynamic": True,
                             "next_at": time.time() + max(1.0, float(info["cycle_s"])) - 0.15, "last_attempt": 0})
            except HTTPException:
                pass
        else:
            try:
                await _send_scene(sid, spd, 1)
            except HTTPException:
                pass
        _save_panel_state({"kind": "scene", "id": sid, "speed": spd})
    elif typ == "preset":
        pid = step.get("id") if step.get("id") in ("busy", "call", "free") else "busy"
        cfg = _load_preset_config()[pid]
        cfg["speed"] = int(_load_settings().get("speed", 25))
        await _preset_apply_persistent(pid, cfg, None)
    elif typ == "pixels":
        gal = extras.load_pixel_gallery().get("items") or []
        art = next((a for a in gal if a.get("id") == step.get("id")), gal[0] if gal else None)
        if art:
            w, h = await bridge.panel_size()
            png = imaging.pixels_to_png(art.get("pixels") or {}, w, h)
            try:
                await bfile("/image", png, "pixels.png", {"fit": "stretch"})
            except HTTPException:
                pass
            _save_panel_state({"kind": "pixels", "pixels": art.get("pixels") or {}, "name": art.get("name")})


async def _playlist_tick() -> None:
    global _playlist_is_active_fast
    if _splash_active() or _alarm_holding:
        return
    async with _playlist_lock:
        st = extras.load_playlist()
        if not st.get("active"):
            _playlist_is_active_fast = False
            return
        _playlist_is_active_fast = True
        steps = st.get("steps") or []
        if not steps:
            st["active"] = False
            _playlist_is_active_fast = False
            extras.save_playlist(st)
            return
        now = time.time()
        now_dt = _now_local()
        _sync_yearly_events_now(now_dt=now_dt)
        cur = int(st.get("current", 0)) % len(steps)
        if st.get("current") != cur:
            st["current"] = cur
        started = float(st.get("step_started_at") or 0)

        # Priority takeover for Events continuous countdown window (countdown_lead_min) and
        # first 3 minutes of celebration climax when Playlist includes an "events" step.
        ev_step_idx = next((i for i, s in enumerate(steps) if s.get("type") == "events"), None)
        if ev_step_idx is not None:
            prio, min_ds = _events_priority_window_active(now_dt=now_dt)
            if prio and steps[cur].get("type") != "events":
                wait_scroll = False
                if (started > 0 and steps[cur].get("type") == "text"
                        and min_ds > 15.0 and bool(_playlist_text_state.get("scrolls"))):
                    cyc = float(_playlist_text_state.get("cycle_s") or 0.0)
                    t0 = float(_playlist_text_state.get("started_at") or started)
                    if cyc > 0.2:
                        passes_done = max(1, int(math.ceil(max(0.01, now - t0) / cyc)))
                        if now < (t0 + passes_done * cyc - 0.001):
                            wait_scroll = True
                if not wait_scroll:
                    st["current"] = ev_step_idx
                    st["step_started_at"] = now
                    extras.save_playlist(st)
                    await _playlist_activate(steps[ev_step_idx], force=True)
                    return

        if not _playlist_step_runnable(steps[cur], now_dt):
            nxt = _playlist_pick_next_step(steps, (cur + 1) % len(steps), now_dt)
            if nxt is None:
                if (started > 0 or extras.load_events().get("active")
                        or ha_mqtt.load_sensors().get("active")
                        or extras.load_finance().get("active")):
                    _events_off()
                    _sensors_off()
                    _finance_off()
                    st["step_started_at"] = 0
                    extras.save_playlist(st)
                    await _clear_panel_black()
                return
            st["current"] = nxt
            st["step_started_at"] = now
            extras.save_playlist(st)
            await _playlist_activate(steps[nxt], force=True)
            return

        if started <= 0:
            st["step_started_at"] = now
            extras.save_playlist(st)
            await _playlist_activate(steps[cur], force=True)
            return
        cur_type = steps[cur].get("type")
        if cur_type in extras.PLAYLIST_NO_DURATION_TYPES:
            # events/sensors/finance steps: no Playlist duration. Their own FSM signals
            # completion only after the current event/card has played its full screen cycle.
            if len(steps) <= 1:
                return
            if cur_type == "events":
                done = _playlist_events_cycle_complete(now=now, now_dt=now_dt)
            elif cur_type == "sensors":
                done = _playlist_sensors_screen_complete(now=now)
            else:
                done = _playlist_finance_screen_complete(now=now)
            if not done:
                return
            if cur_type == "events":
                est = extras.load_events()
                n_ev = len(extras.enabled_events(est.get("items") or []))
                if n_ev > 1:
                    est["idx"] = (int(est.get("idx") or 0) + 1) % n_ev
                    est["event_id"] = ""
                    extras.save_events(est)
            nxt = _playlist_pick_next_step(steps, (cur + 1) % len(steps), now_dt)
            if nxt is None:
                return
            if nxt == cur:
                st["step_started_at"] = now
                extras.save_playlist(st)
                await _playlist_activate(steps[cur], force=True)
                return
            st["current"] = nxt
            st["step_started_at"] = now
            extras.save_playlist(st)
            await _playlist_activate(steps[nxt], force=True)
            return
        dur = int(steps[cur].get("duration") or 0)
        if dur > 0 and now - started >= dur:
            if len(steps) <= 1:
                return
            if not _playlist_step_can_finish(steps[cur], started, now, now_dt):
                return
            nxt = _playlist_pick_next_step(steps, (cur + 1) % len(steps), now_dt)
            if nxt is None:
                return
            if nxt == cur:
                st["step_started_at"] = now
                extras.save_playlist(st)
                return
            st["current"] = nxt
            st["step_started_at"] = now
            extras.save_playlist(st)
            await _playlist_activate(steps[nxt], force=True)


# ---- alarms / sunrise

_last_gw_alarm_sig = ""
_last_gw_alarm_sync_at = 0.0


def _build_gateway_alarms_payload(ast: Optional[dict] = None) -> dict:
    ast = ast if isinstance(ast, dict) else extras.load_alarms()
    sst = _load_settings()
    clk = _load_clock()
    try:
        tz_off = int(datetime.now(ZoneInfo(sst.get("tz", "Europe/Moscow"))).utcoffset().total_seconds())
    except Exception:  # noqa: BLE001
        tz_off = 10800
    items = []
    for a in ast.get("alarms") or []:
        if not isinstance(a, dict):
            continue
        items.append({
            "time": str(a.get("time") or "07:00")[:5],
            "days": [int(d) for d in (a.get("days") or []) if isinstance(d, (int, str)) and str(d).isdigit()],
            "enabled": bool(a.get("enabled", True)),
            "sunrise_min": max(1, min(90, int(a.get("sunrise_min", 20) or 20))),
            "animation": str(a.get("animation") or "sun_digits"),
            "brightness": max(1, min(100, int(a.get("brightness", 70) or 70))),
        })
    return {
        "enabled": bool(ast.get("enabled", True)),
        "tz_offset_s": tz_off,
        "restore_brightness": max(1, min(100, int(sst.get("brightness", 35) or 35))),
        "flip": bool(sst.get("flip", False)),
        "clock_color": str(clk.get("color") or "00ff88").lstrip("#")[:6],
        "alarms": items,
    }


async def _sync_alarms_to_gateway(force: bool = False, ast: Optional[dict] = None) -> None:
    global _last_gw_alarm_sig, _last_gw_alarm_sync_at
    payload = _build_gateway_alarms_payload(ast)
    sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    now = time.time()
    if not force and sig == _last_gw_alarm_sig and (now - _last_gw_alarm_sync_at) < 120.0:
        return
    _last_gw_alarm_sync_at = now
    try:
        res = await bridge.post_json("/gateway/alarms", payload)
        if isinstance(res, dict) and res.get("synced"):
            _last_gw_alarm_sig = sig
    except Exception:  # noqa: BLE001
        pass


_last_gw_sleep_sig = ""
_last_gw_sleep_sync_at = 0.0


def _build_gateway_sleep_payload(slp: Optional[dict] = None) -> dict:
    slp = slp if isinstance(slp, dict) else extras.load_sleep()
    sst = _load_settings()
    try:
        tz_off = int(datetime.now(ZoneInfo(sst.get("tz", "Europe/Moscow"))).utcoffset().total_seconds())
    except Exception:  # noqa: BLE001
        tz_off = 10800
    days = []
    for d in (slp.get("days") if isinstance(slp.get("days"), list) else []):
        try:
            di = int(d)
            if 0 <= di <= 6 and di not in days:
                days.append(di)
        except (TypeError, ValueError):
            pass
    return {
        "enabled": bool(slp.get("enabled", True)),
        "sleep_at": str(slp.get("sleep_at") or "00:30")[:5],
        "wake_at": str(slp.get("wake_at") or "07:00")[:5],
        "days": sorted(days),
        "dim_min": max(0, min(60, int(slp.get("dim_min", 0) or 0))),
        "restore_last": bool(slp.get("restore_last", True)),
        "tz_offset_s": tz_off,
        "restore_brightness": max(1, min(100, int(sst.get("brightness", 35) or 35))),
        "flip": bool(sst.get("flip", False)),
        "lang": _ui_lang(),
    }


async def _sync_sleep_to_gateway(force: bool = False, slp: Optional[dict] = None) -> None:
    global _last_gw_sleep_sig, _last_gw_sleep_sync_at
    payload = _build_gateway_sleep_payload(slp)
    sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    now = time.time()
    if not force and sig == _last_gw_sleep_sig and (now - _last_gw_sleep_sync_at) < 120.0:
        return
    _last_gw_sleep_sync_at = now
    try:
        res = await bridge.post_json("/gateway/sleep", payload)
        if isinstance(res, dict) and res.get("synced"):
            _last_gw_sleep_sig = sig
    except Exception:  # noqa: BLE001
        pass


def _alarm_next_sunrise(alarm: dict, now: datetime) -> datetime:
    h, m = extras._hm(alarm.get("time", "07:00"), (7, 0))
    adt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    sm = max(1, min(90, int(alarm.get("sunrise_min", 20) or 20)))
    return adt - timedelta(seconds=sm * 60)


async def _alarm_end_active(restore: bool = True) -> None:
    global _alarm_holding
    st = extras.load_alarms()
    rt = st.get("runtime") or {}
    rt.update({"active_id": None, "phase": None, "started_at": 0.0, "last_step": -1,
               "last_key": "", "ring_until": 0.0})
    st["runtime"] = rt
    extras.save_alarms(st)
    _alarm_holding = False
    if restore:
        try:
            mode, _ = extras.sleep_window_state(_now_local(), extras.load_sleep())
            if mode in ("off", "dim"):
                await _sleep_tick(force=True)
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            await _apply_saved_hardware()
            await _restore_last_content(immediate=True)
        except Exception:  # noqa: BLE001
            pass


async def _alarm_tick() -> None:
    global _alarm_holding
    st = extras.load_alarms()
    await _sync_alarms_to_gateway(force=False, ast=st)
    rt = st.get("runtime") or {}
    alarms = [a for a in st.get("alarms") or [] if a.get("enabled", True)]
    if not st.get("enabled"):
        if _alarm_holding or rt.get("active_id"):
            await _alarm_end_active()
        return
    now = _now_local()
    now_ts = time.time()
    live_hhmm = now.strftime("%H:%M")
    if rt.get("active_id"):
        alarm = next((a for a in alarms if str(a.get("id")) == str(rt.get("active_id"))), None)
        if not alarm:
            await _alarm_end_active()
            return
        phase = rt.get("phase")
        sunrise_min = max(1, min(90, int(alarm.get("sunrise_min", 20) or 20)))
        total_s = sunrise_min * 60
        target_b = max(1, min(100, int(alarm.get("brightness", 70) or 70)))
        variant = alarm.get("animation") if alarm.get("animation") in extras.ALARM_ANIM_IDS else "sun_digits"
        started_at = float(rt.get("started_at") or now_ts)
        # Auto-heal stale future started_at caused by naive datetime.timestamp() in older containers
        if started_at > now_ts + 30.0:
            wdt_fix = _alarm_next_sunrise(alarm, now)
            already_fix = max(0.0, (now - wdt_fix).total_seconds())
            started_at = now_ts - already_fix
            rt["started_at"] = started_at
            rt["last_step"] = -1
            rt["last_key"] = ""
            st["runtime"] = rt
            extras.save_alarms(st)
        if phase == "sunrise":
            elapsed = max(0.0, now_ts - started_at)
            progress = max(0.0, min(1.0, elapsed / total_s))
            _alarm_holding = True
            if elapsed >= total_s:
                rt["phase"] = "ring"
                rt["ring_until"] = now_ts + 180.0
                ring_key = f"ring:{alarm.get('id')}:{variant}:{live_hhmm}"
                rt["last_key"] = ring_key
                st["runtime"] = rt
                extras.save_alarms(st)
                try:
                    media = await asyncio.to_thread(extras.build_alarm_loop_media, variant, 1.0, live_hhmm, True)
                    bst = await bridge.status()
                    if bst.get("connected"):
                        await bridge.call("POST", "/power", json={"on": True})
                        await bridge.call("POST", "/brightness", json={"level": target_b})
                        await bridge.call("POST", "/gif",
                                          files={"file": ("alarm_ring.gif", media["gif"], "image/gif")},
                                          data={"speed": "600", "raw": "true"})
                except Exception:  # noqa: BLE001
                    rt["last_key"] = ""
                    extras.save_alarms(st)
                return
            step = int(progress * 20)
            push_key = f"sunrise:{alarm.get('id')}:{variant}:{step}:{live_hhmm}"
            if push_key != str(rt.get("last_key") or ""):
                rt["last_step"] = step
                rt["last_key"] = push_key
                st["runtime"] = rt
                extras.save_alarms(st)
                try:
                    media = await asyncio.to_thread(extras.build_alarm_loop_media, variant, progress, live_hhmm, False)
                    bst = await bridge.status()
                    if bst.get("connected"):
                        level = max(1, min(100, int(round(1 + (target_b - 1) * progress))))
                        await bridge.call("POST", "/power", json={"on": True})
                        await bridge.call("POST", "/brightness", json={"level": level})
                        await bridge.call("POST", "/gif",
                                          files={"file": ("alarm.gif", media["gif"], "image/gif")},
                                          data={"speed": "600", "raw": "true"})
                except Exception:  # noqa: BLE001
                    rt["last_key"] = ""
                    extras.save_alarms(st)
            return
        if phase == "ring":
            if now_ts >= float(rt.get("ring_until") or 0):
                await _alarm_end_active()
            else:
                _alarm_holding = True
                ring_key = f"ring:{alarm.get('id')}:{variant}:{live_hhmm}"
                if ring_key != str(rt.get("last_key") or ""):
                    rt["last_key"] = ring_key
                    st["runtime"] = rt
                    extras.save_alarms(st)
                    try:
                        media = await asyncio.to_thread(extras.build_alarm_loop_media, variant, 1.0, live_hhmm, True)
                        bst = await bridge.status()
                        if bst.get("connected"):
                            await bridge.call("POST", "/power", json={"on": True})
                            await bridge.call("POST", "/brightness", json={"level": target_b})
                            await bridge.call("POST", "/gif",
                                              files={"file": ("alarm_ring.gif", media["gif"], "image/gif")},
                                              data={"speed": "600", "raw": "true"})
                    except Exception:  # noqa: BLE001
                        rt["last_key"] = ""
                        extras.save_alarms(st)
            return
        await _alarm_end_active()
        return
    # Alarm-only schedule: Sleep mode (auto panel off/on) is handled separately by _sleep_tick().
    today_candidates = []
    for a in alarms:
        days = a.get("days")
        try:
            day_ids = [int(d) for d in (days if isinstance(days, list) else [])]
        except Exception:  # noqa: BLE001
            day_ids = []
        if day_ids and now.weekday() not in day_ids:
            continue
        wdt = _alarm_next_sunrise(a, now)
        if wdt.date() == now.date():
            today_candidates.append((wdt, a))
    for wdt, a in sorted(today_candidates, key=lambda x: x[0]):
        h, m = extras._hm(a.get("time", "07:00"), (7, 0))
        adt = now.replace(hour=h, minute=m, second=0, microsecond=0)
        fired_key = f"{now.strftime('%Y-%m-%d')}|{a.get('id')}|{a.get('time')}"
        if wdt <= now < adt + timedelta(minutes=5) and rt.get("fired_key") != fired_key:
            # Never call naive wdt.timestamp() (Docker OS timezone is UTC while `now`/`wdt` are local!).
            already_s = max(0.0, (now - wdt).total_seconds())
            rt.update({"active_id": str(a.get("id")), "phase": "sunrise", "started_at": now_ts - already_s,
                       "last_step": -1, "last_key": "", "ring_until": 0.0, "fired_key": fired_key})
            st["runtime"] = rt
            extras.save_alarms(st)
            _sleep_yield_to_alarm()
            _alarm_holding = True
            try:
                bst = await bridge.status()
                if bst.get("connected"):
                    await bridge.call("POST", "/power", json={"on": True})
                    await bridge.call("POST", "/brightness", json={"level": 1})
            except Exception:  # noqa: BLE001
                pass
            return


def _sleep_yield_to_alarm() -> None:
    """Alarm sunrise/ring has priority over Sleep mode: drop sleep holding without restoring."""
    global _sleep_holding
    _sleep_holding = False
    try:
        slp = extras.load_sleep()
        rt = slp.get("runtime") or {}
        if rt.get("mode") not in (None, "awake") or rt.get("sleep_applied") or int(rt.get("dim_level", -1)) >= 0:
            rt.update({"mode": "awake", "sleep_applied": False, "dim_level": -1, "last_key": ""})
            slp["runtime"] = rt
            extras.save_sleep(slp)
    except Exception:  # noqa: BLE001
        pass


async def _sleep_tick(force: bool = False) -> None:
    """Independent Sleep mode tick: dim -> panel off at bedtime -> panel on at wake time.

    Alarm sunrise/ring always overrides Sleep mode; when the alarm ends and the Sleep
    window is still active, _alarm_end_active() hands control back to this tick.
    """
    global _sleep_holding
    slp = extras.load_sleep()
    await _sync_sleep_to_gateway(force=False, slp=slp)
    rt = slp.get("runtime") or {}
    ast = extras.load_alarms()
    art = ast.get("runtime") or {}
    if bool(art.get("active_id")) or _alarm_holding:
        if rt.get("mode") not in (None, "awake") or rt.get("sleep_applied") or int(rt.get("dim_level", -1)) >= 0:
            _sleep_yield_to_alarm()
        return
    now = _now_local()
    mode, prog = extras.sleep_window_state(now, slp)
    saved_b = max(1, min(100, int(_load_settings().get("brightness", 80) or 80)))

    if mode == "awake":
        if rt.get("mode") not in (None, "awake") or rt.get("sleep_applied") or int(rt.get("dim_level", -1)) >= 0 or _sleep_holding:
            was_off = rt.get("mode") == "off" or bool(rt.get("sleep_applied"))
            rt.update({"mode": "awake", "sleep_applied": False, "dim_level": -1, "last_key": ""})
            slp["runtime"] = rt
            extras.save_sleep(slp)
            _sleep_holding = False
            try:
                _sync_yearly_events_now(now_dt=now)
            except Exception:  # noqa: BLE001
                pass
            try:
                await _apply_saved_hardware()
                if was_off and slp.get("restore_last", True):
                    await _restore_last_content(immediate=True)
            except Exception:  # noqa: BLE001
                pass
        return

    if mode == "dim":
        level = max(1, min(100, int(round(saved_b * (1.0 - prog)))))
        if _sleep_holding:
            _sleep_holding = False
        if rt.get("mode") != "dim" or int(rt.get("dim_level", -1)) != level or not rt.get("sleep_applied"):
            rt.update({"mode": "dim", "sleep_applied": True, "dim_level": level, "last_key": ""})
            slp["runtime"] = rt
            extras.save_sleep(slp)
            try:
                await bridge.call("POST", "/brightness", json={"level": level})
            except bridge.BridgeError:
                pass
        return

    # mode == "off"
    if rt.get("mode") != "off" or not rt.get("sleep_applied") or int(rt.get("dim_level", -1)) != -1 or not _sleep_holding:
        rt.update({"mode": "off", "sleep_applied": True, "dim_level": -1, "last_key": ""})
        slp["runtime"] = rt
        extras.save_sleep(slp)
        _sleep_holding = True
        try:
            await bridge.call("POST", "/power", json={"on": False})
        except bridge.BridgeError:
            pass
    else:
        _sleep_holding = True


# ---- extra API endpoints

def _events_public_state(st: dict) -> dict:
    now = _now_local()
    _sync_yearly_events_now(st, now)
    items = []
    for ev in extras.sorted_events(st.get("items") or [], now):
        try:
            phase, val = extras.event_phase(ev, now)
            sec_left = round(extras.event_seconds_left(ev, now), 3)
            days = val if phase in ("days", "past") else 0
        except Exception:  # noqa: BLE001
            phase, val, sec_left, days = "days", 0, 0, 0
        items.append({
            **ev,
            "enabled": extras.is_event_enabled(ev),
            "days": days,
            "today": phase == "celebrate",
            "phase": phase,
            "seconds_left": sec_left,
        })
    return {**st, "items": items}


@app.get("/api/events")
async def events_get():
    st = extras.load_events()
    pub = _events_public_state(st)
    active = bool(st.get("active") and extras.enabled_events(st.get("items")))
    return {
        "state": pub,
        "fonts": extras.FONT_OPTIONS,
        "icons": extras.EVENT_ICONS,
        "active": active,
        "celebrate_s": extras.EVENT_CELEBRATE_S,
    }


@app.put("/api/events")
async def events_put(payload: dict):
    # Accepts {font,color,duration,countdown_lead_min,items} and saves atomically under _events_lock
    pushed = False
    need_all_off = False
    async with _events_lock:
        now_dt = _now_local()
        prev_st = extras.load_events()
        was_active = bool(prev_st.get("active"))
        prev_en_sorted = extras.sorted_events(extras.enabled_events(prev_st.get("items") or []), now_dt)
        prev_idx = _event_resolve_idx(prev_st, prev_en_sorted) if prev_en_sorted else 0
        prev_ev_id = (
            str(prev_en_sorted[prev_idx].get("id") or "")
            if prev_en_sorted
            else str(prev_st.get("event_id") or "")
        )

        st = dict(prev_st)
        if "font" in payload:
            st["font"] = kfonts.normalize_font(payload["font"])
        if "color" in payload:
            st["color"] = str(payload["color"] or "ffb020").lstrip("#")[:6]
        if "duration" in payload:
            # "Смена экранов, с": integer 5..60 (default 8); legacy 3..30 values are clamped.
            st["duration"] = extras.normalize_event_screen_s(payload["duration"], extras.EVENT_DEFAULT_SCREEN_S)
        if "countdown_lead_min" in payload:
            # "Непрерывный отсчёт, мин до события": integer 0..120 (0 = off, default 10).
            st["countdown_lead_min"] = extras.normalize_event_countdown_lead_min(
                payload["countdown_lead_min"], extras.EVENT_DEFAULT_COUNTDOWN_LEAD_MIN,
            )
        if isinstance(payload.get("items"), list):
            st["items"] = payload["items"]
        # normalize/save through load after writing raw items
        extras._state_save(extras.EVENTS_FILE, st)
        st = extras.load_events()
        extras.sync_yearly_event_dates(st, now_dt)
        st["font"] = kfonts.normalize_font(st.get("font"))

        new_en_sorted = extras.sorted_events(extras.enabled_events(st.get("items") or []), now_dt)
        next_idx = 0
        next_ev_id = ""
        prev_was_disabled = False
        if not new_en_sorted:
            st["active"] = False
            need_all_off = was_active
        elif was_active:
            found = (
                next((i for i, e in enumerate(new_en_sorted) if str(e.get("id") or "") == prev_ev_id), None)
                if prev_ev_id
                else None
            )
            if found is not None:
                next_idx = found
            else:
                prev_was_disabled = bool(prev_ev_id)
                next_idx = prev_idx % len(new_en_sorted)
            next_ev_id = str(new_en_sorted[next_idx].get("id") or "")

        st["last_key"] = ""
        st["last_attempt"] = 0
        st["idx"] = next_idx
        st["sub_stage"] = "title"
        st["event_id"] = next_ev_id
        st["cont_event_id"] = ""
        st["cont_end_val"] = 0
        st["shown_at"] = 0.0
        st["cd_ticks"] = 0
        st["last_cd_val"] = -1
        st["cd_next_at"] = 0.0
        st["stage_val"] = None
        st["stage_dur"] = None
        st["stage_scrolls"] = False
        extras.save_events(st)
        # Any cached/staged media used the old settings; reset it so active Events apply the
        # new font/color/duration/countdown window/enabled list immediately.
        _reset_event_prefetch_cache()
        if was_active and new_en_sorted and prev_was_disabled:
            pushed = await _event_start_screen_locked()
            st = extras.load_events()

    if need_all_off:
        pl = extras.load_playlist()
        if pl.get("active"):
            await _playlist_tick()
        else:
            ps = _load_panel_state()
            if isinstance(ps, dict) and ps.get("kind") == "events":
                _save_panel_state(None)
            await _clear_panel_black()
        st = extras.load_events()

    return {
        "ok": True,
        "state": _events_public_state(st),
        "active": bool(st.get("active")),
        "celebrate_s": extras.EVENT_CELEBRATE_S,
        "pushed": bool(pushed),
    }


@app.post("/api/events/show")
async def events_show():
    async with _events_lock:
        now_dt = _now_local()
        st = _sync_yearly_events_now(extras.load_events(), now_dt)
        if not st.get("items"):
            raise HTTPException(
                400,
                "нет событий — добавьте хотя бы одно" if _ui_lang() == "ru" else "No events — add at least one event",
            )
        if not extras.enabled_events(st.get("items") or []):
            raise HTTPException(
                400,
                "нет включённых событий — включите хотя бы одно"
                if _ui_lang() == "ru"
                else "No enabled events — enable at least one event",
            )
        _modes_off()
        _reset_event_prefetch_cache()
        st = _sync_yearly_events_now(extras.load_events(), now_dt)
        st["active"] = True
        st["started_at"] = time.time()
        st["idx"] = 0
        st["sub_stage"] = "title"
        st["event_id"] = ""
        st["cont_event_id"] = ""
        st["cont_end_val"] = 0
        st["shown_at"] = 0.0
        st["cd_ticks"] = 0
        st["last_cd_val"] = -1
        st["last_key"] = ""
        st["last_attempt"] = 0
        st["was_connected"] = False
        st["cd_next_at"] = 0.0
        st["stage_val"] = None
        st["stage_dur"] = None
        st["stage_scrolls"] = False
        extras.save_events(st)
        _save_panel_state({"kind": "events"})
        pushed = await _event_start_screen_locked()
    return {"ok": True, "pushed": bool(pushed)}


@app.post("/api/events/stop")
async def events_stop():
    _events_off()
    return {"ok": True}


@app.get("/api/events/preview")
async def events_preview(index: int = 0, lang: Optional[str] = None):
    now_dt = _now_local()
    st = _sync_yearly_events_now(extras.load_events(), now_dt)
    items = extras.enabled_events(st.get("items") or [])
    if not items:
        raise HTTPException(404, "no enabled events")
    items = extras.sorted_events(items, now_dt)
    ev = items[index % len(items)]
    media = await asyncio.to_thread(extras.build_event_media, ev, st, now_dt, False, _ui_lang(lang))
    return Response(content=media["gif"], media_type="image/gif", headers={"Cache-Control": "no-cache"})


@app.get("/api/reminders")
async def reminders_get():
    return {"state": extras.load_reminders(), "fonts": kfonts.FONT_OPTIONS, "active": _reminder_active}


@app.put("/api/reminders")
async def reminders_put(payload: dict):
    st = extras.load_reminders()
    new_font = kfonts.normalize_font(payload["font"]) if "font" in payload else None
    if new_font is not None:
        st["font"] = new_font
    if isinstance(payload.get("items"), list):
        st["items"] = payload["items"]
    if new_font is not None:
        for it in st.get("items") or []:
            if isinstance(it, dict):
                it["font"] = new_font
    extras._state_save(extras.REMINDERS_FILE, st)
    st = extras.load_reminders()
    extras.save_reminders(st)
    return {"ok": True, "state": st, "fonts": kfonts.FONT_OPTIONS}


@app.post("/api/reminders/dismiss")
async def reminders_dismiss():
    global _reminder_task, _reminder_active
    _cancel_connect_splash()
    t = _reminder_task
    if t is not None and not t.done():
        t.cancel()
        try:
            await t
        except BaseException:  # noqa: BLE001
            pass
    _reminder_task = None
    _reminder_active = None
    try:
        await _restore_last_content(immediate=True)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@app.get("/api/reminders/preview")
async def reminders_preview(index: int = 0, font: Optional[str] = None):
    st = extras.load_reminders()
    items = st.get("items") or []
    if not items:
        raise HTTPException(404, "no reminders")
    item = dict(items[index % len(items)])
    eff_font = kfonts.normalize_font(font or st.get("font") or item.get("font"))
    item["font"] = eff_font
    media = await asyncio.to_thread(extras.build_reminder_media, item, eff_font)
    return Response(content=media["gif"], media_type="image/gif", headers={"Cache-Control": "no-cache"})


@app.get("/api/finance")
async def finance_get():
    st = extras.load_finance()
    try:
        rates, stale = await extras.finance_rates(st)
    except Exception:  # noqa: BLE001
        rates, stale = (st.get("cache") or {}).get("rates") or {}, True
    items = []
    for it in st.get("items") or []:
        r = rates.get(it["code"]) or {}
        items.append({**it, "price": r.get("price"), "change": r.get("change")})
    return {"state": st, "items": items, "stale": bool(stale), "updated_at": (st.get("cache") or {}).get("fetched_at") or 0}


@app.put("/api/finance")
async def finance_put(payload: dict):
    st = extras.load_finance()
    raw = {str(it.get("id")): it for it in (payload.get("items") or []) if isinstance(it, dict)}
    for it in st["items"]:
        if it["id"] in raw:
            it["enabled"] = bool(raw[it["id"]].get("enabled", it["enabled"]))
    if "rotate_s" in payload:
        try:
            st["rotate_s"] = max(2, min(60, int(payload["rotate_s"])))
        except (TypeError, ValueError):
            pass
    if "refresh_min" in payload:
        try:
            st["refresh_min"] = max(1, min(240, int(payload["refresh_min"])))
        except (TypeError, ValueError):
            pass
    st["last_key"] = ""
    st["last_attempt"] = 0
    extras.save_finance(st)
    pushed = await _push_finance(force=True) if st.get("active") else False
    return {"ok": True, "state": st, "pushed": bool(pushed)}


@app.post("/api/finance/show")
async def finance_show():
    _modes_off()
    st = extras.load_finance()
    if not any(it.get("enabled") for it in st.get("items") or []):
        raise HTTPException(400, "выберите хотя бы один инструмент")
    st["active"] = True
    st["started_at"] = time.time()
    st["last_key"] = ""
    st["last_attempt"] = 0
    st["was_connected"] = False
    extras.save_finance(st)
    _save_panel_state({"kind": "finance"})
    pushed = await _push_finance(force=True)
    return {"ok": True, "pushed": bool(pushed)}


@app.post("/api/finance/stop")
async def finance_stop():
    _finance_off()
    return {"ok": True}


@app.get("/api/finance/preview")
async def finance_preview(index: int = 0):
    st = extras.load_finance()
    items = [it for it in st.get("items") or [] if it.get("enabled")]
    if not items:
        raise HTTPException(404, "no instruments")
    try:
        rates, stale = await extras.finance_rates(st)
    except Exception:  # noqa: BLE001
        rates, stale = (st.get("cache") or {}).get("rates") or {}, True
    item = items[index % len(items)]
    r = rates.get(item["code"]) or {}
    img = await asyncio.to_thread(extras.render_finance_frame, item, r.get("price"), r.get("change"), stale)
    png = await asyncio.to_thread(extras._encode_png, img)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-cache"})


@app.get("/api/alarms")
async def alarms_get():
    st = extras.load_alarms()
    return {"state": st, "animations": extras.ALARM_ANIMATIONS, "active": st.get("runtime") or {}}


@app.put("/api/alarms")
async def alarms_put(payload: dict):
    extras.load_sleep()  # ensure legacy night_* values are migrated before alarms.json is rewritten
    st = extras.load_alarms()
    if "enabled" in payload:
        st["enabled"] = bool(payload["enabled"])
    if isinstance(payload.get("alarms"), list):
        st["alarms"] = payload["alarms"]
    clean = []
    for i, a in enumerate(st.get("alarms") or []):
        if not isinstance(a, dict):
            continue
        try:
            hh, mm = extras._hm(str(a.get("time") or "07:00"))
        except Exception:  # noqa: BLE001
            hh, mm = 7, 0
        days = []
        for d in (a.get("days") if isinstance(a.get("days"), list) else []):
            try:
                di = int(d)
                if 0 <= di <= 6:
                    days.append(di)
            except (TypeError, ValueError):
                pass
        clean.append({
            "id": str(a.get("id") or f"a{i+1}"),
            "time": f"{hh:02d}:{mm:02d}",
            "days": sorted(set(days)),
            "enabled": bool(a.get("enabled", True)),
            "sunrise_min": max(1, min(90, int(a.get("sunrise_min", 20) or 20))),
            "animation": a.get("animation") if a.get("animation") in extras.ALARM_ANIM_IDS else "sun_digits",
            "brightness": max(1, min(100, int(a.get("brightness", 70) or 70))),
        })
    st["alarms"] = clean
    st["runtime"] = {k: v for k, v in (st.get("runtime") or {}).items() if k != "night_applied"}
    extras.save_alarms(st)
    asyncio.create_task(_sync_alarms_to_gateway(force=True, ast=st))
    return {"ok": True, "state": st, "animations": extras.ALARM_ANIMATIONS}


@app.post("/api/alarms/dismiss")
async def alarms_dismiss():
    st = extras.load_alarms()
    rt = st.get("runtime") or {}
    if rt.get("active_id"):
        await _alarm_end_active()
    return {"ok": True}


def _normalize_sleep_state(payload: dict, base: dict) -> dict:
    st = dict(extras.SLEEP_DEFAULT)
    for k in ("enabled", "sleep_at", "wake_at", "days", "dim_min", "restore_last"):
        if k in base:
            st[k] = base.get(k)
    if "enabled" in payload:
        st["enabled"] = bool(payload["enabled"])
    for k, fb in (("sleep_at", "00:30"), ("wake_at", "07:00")):
        if isinstance(payload.get(k), str):
            hh, mm = extras._hm(payload[k], extras._hm(str(st.get(k) or fb), extras._hm(fb, (0, 30))))
            st[k] = f"{hh:02d}:{mm:02d}"
    if isinstance(payload.get("days"), list):
        days = []
        for d in payload["days"]:
            try:
                di = int(d)
                if 0 <= di <= 6 and di not in days:
                    days.append(di)
            except (TypeError, ValueError):
                pass
        st["days"] = sorted(days)
    if "dim_min" in payload:
        try:
            st["dim_min"] = max(0, min(60, int(payload.get("dim_min") or 0)))
        except (TypeError, ValueError):
            st["dim_min"] = 0
    if "restore_last" in payload:
        st["restore_last"] = bool(payload["restore_last"])
    rt = base.get("runtime") if isinstance(base.get("runtime"), dict) else {}
    out_rt = dict(extras.SLEEP_DEFAULT["runtime"])
    out_rt.update(rt)
    st["runtime"] = out_rt
    return st


@app.get("/api/sleep")
async def sleep_get():
    slp = extras.load_sleep()
    return {"state": slp}


@app.put("/api/sleep")
async def sleep_put(payload: dict):
    base = extras.load_sleep()
    old_sched = (base.get("enabled"), base.get("sleep_at"), base.get("wake_at"), base.get("days"), base.get("dim_min"), base.get("restore_last"))
    st = _normalize_sleep_state(payload, base)
    new_sched = (st.get("enabled"), st.get("sleep_at"), st.get("wake_at"), st.get("days"), st.get("dim_min"), st.get("restore_last"))
    if old_sched != new_sched:
        st["runtime"] = dict(extras.SLEEP_DEFAULT["runtime"])
    extras.save_sleep(st)
    asyncio.create_task(_sync_sleep_to_gateway(force=True, slp=st))
    try:
        await _sleep_tick(force=True)
    except Exception:  # noqa: BLE001
        pass
    st = extras.load_sleep()
    return {"ok": True, "state": st}


@app.get("/api/alarms/preview")
async def alarms_preview(animation: str = "sun_digits", p: float = 0.5, time: str = "07:00"):
    if animation not in extras.ALARM_ANIM_IDS:
        raise HTTPException(400, "unknown animation")
    pval = max(0.0, min(1.0, float(p)))
    media = await asyncio.to_thread(extras.build_alarm_loop_media, animation, pval, str(time)[:5], pval >= 0.99)
    return Response(content=media["gif"], media_type="image/gif", headers={"Cache-Control": "no-cache"})


@app.get("/api/playlist")
async def playlist_get():
    st = extras.load_playlist()
    gal = extras.load_pixel_gallery().get("items") or []
    return {
        "state": st,
        "types": extras.PLAYLIST_STEP_TYPES,
        "scenes": presets.SCENES,
        "presets": [{"id": "busy", "name": "ЗАНЯТ"}, {"id": "call", "name": "ЗВОНОК"}, {"id": "free", "name": "СВОБОДЕН"}],
        "pixels": [{"id": it["id"], "name": it["name"], "count": it.get("count", 0)} for it in gal],
    }


@app.put("/api/playlist")
async def playlist_put(payload: dict):
    st = extras.load_playlist()
    if isinstance(payload.get("steps"), list):
        raw = []
        for s in payload["steps"]:
            if isinstance(s, dict) and s.get("type") in [t["id"] for t in extras.PLAYLIST_STEP_TYPES]:
                raw.append(s)
        st["steps"] = raw
        if st.get("active"):
            st["current"] = min(int(st.get("current", 0)), max(0, len(raw) - 1))
            st["step_started_at"] = time.time()
    extras._state_save(extras.PLAYLIST_FILE, st)
    st = extras.load_playlist()
    extras.save_playlist(st)
    return {"ok": True, "state": st}


@app.post("/api/playlist/start")
async def playlist_start():
    st = extras.load_playlist()
    if not st.get("steps"):
        raise HTTPException(400, "плейлист пуст — добавьте шаги")
    old = extras.load_playlist()
    resume = old.get("resume") if old.get("active") else _panel_resume_snapshot()
    _modes_off()
    now_dt = _now_local()
    est = _sync_yearly_events_now(extras.load_events(), now_dt)
    if est.get("idx"):
        est["idx"] = 0
        est["event_id"] = ""
        extras.save_events(est)
    st = extras.load_playlist()
    steps = st["steps"]
    picked = _playlist_pick_next_step(steps, 0, now_dt)
    start_idx = picked if picked is not None else 0
    ev_step_idx = next((i for i, s in enumerate(steps) if s.get("type") == "events"), None)
    if ev_step_idx is not None and _events_priority_window_active(est=est, now_dt=now_dt)[0]:
        start_idx = ev_step_idx
        picked = ev_step_idx
    st["active"] = True
    st["current"] = start_idx
    st["step_started_at"] = time.time() if picked is not None else 0
    st["resume"] = resume
    extras.save_playlist(st)
    if picked is not None:
        await _playlist_activate(steps[start_idx], force=True)
    else:
        await _clear_panel_black()
    return {"ok": True, "state": st}


@app.post("/api/playlist/stop")
async def playlist_stop():
    st = extras.load_playlist()
    resume = st.get("resume")
    was = bool(st.get("active"))
    _playlist_off()
    _clock_off()
    _weather_off()
    _astro_off()
    _eco_off()
    _sensors_off()
    _events_off()
    _finance_off()
    _scene_off()
    _preset_off()
    _timer_off()
    _stop_stream()
    _stop_text_loop()
    restored = False
    if was:
        restored = await _restore_previous_mode(resume)
    return {"ok": True, "restored": bool(restored)}


# --------------------------------------------------------------------------- live panel preview

def _decode_gif_frames(data: bytes) -> tuple[list[Image.Image], int]:
    im = Image.open(io.BytesIO(data))
    n = getattr(im, "n_frames", 1)
    frames: list[Image.Image] = []
    interval = 50
    for i in range(n):
        im.seek(i)
        if i == 0:
            try:
                interval = int(im.info.get("duration") or interval)
            except (TypeError, ValueError):
                pass
        frames.append(im.convert("RGB").copy())
    return frames, max(15, int(interval))


def _split_sprite(img: Image.Image, n: int, interval_ms: int) -> list[Image.Image]:
    w, h = img.size
    n = max(1, min(n, w // 64)) if w >= 64 else 1
    return [img.crop((i * 64, 0, (i + 1) * 64, h)).convert("RGB").copy() for i in range(n)]


async def _text_live_frames(payload: dict) -> tuple[list[Image.Image], int, str] | None:
    effect = str(payload.get("effect") or "auto")
    color = str(payload.get("color") or "00ff88").lstrip("#")[:6]
    text = str(payload.get("text") or "")
    speed = int(payload.get("speed", 25) or 0)
    font_path = payload.get("font_path")
    font_size = int(payload.get("font_size", 16) or 16)
    rainbow = bool(payload.get("rainbow"))
    once = bool(payload.get("once"))

    async def fx(eff: str):
        r = await bridge.call_raw("POST", "/text/fx/preview", json={
            "text": text, "color": color, "effect": eff, "speed": speed,
            "rainbow": rainbow, "font_path": font_path, "font_size": font_size, "once": once,
        })
        try:
            n = int(r.headers.get("x-frames") or 0)
            iv = int(float(r.headers.get("x-interval") or 50))
        except Exception:  # noqa: BLE001
            n, iv = 0, 50
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        if n <= 0:
            n = max(1, img.width // 64)
        frames = _split_sprite(img, n, iv)
        return frames, max(15, iv), f"текст · {text[:20]}"

    try:
        if effect in FX_IDS:
            return await fx(effect)
        r = await bridge.call_raw("POST", "/text/preview", json={
            "text": text, "color": color, "rainbow": rainbow,
            "font_path": font_path, "font_size": font_size,
        })
        width = int(r.headers.get("x-text-width") or 0)
        if effect == "scroll_left" or (effect == "auto" and width > 64):
            return await fx("scroll_left")
        if effect == "scroll_right":
            return await fx("scroll_right")
        strip = Image.open(io.BytesIO(r.content)).convert("RGB")
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        img.paste(strip, ((64 - strip.width) // 2, 0))
        return [img], 0, f"текст · {text[:20]}"
    except Exception:  # noqa: BLE001
        return None


async def _live_panel_meta_raw() -> dict:
    """Return key/label/kind for whatever is currently on the panel (cheap, no sprite build)."""
    now = time.time()
    if _notify_active:
        return {
            "key": f"notify:{int(float(_notify_active.get('until') or 0))}:{_notify_active.get('text')}",
            "label": "уведомление · " + str(_notify_active.get("text") or "")[:24],
            "kind": "notify",
        }
    if _reminder_active:
        rid = _reminder_active.get("id")
        return {"key": f"reminder:{rid}:{int(float(_reminder_active.get('until') or 0))}",
                "label": "напоминание · " + str(_reminder_active.get("text") or "")[:24], "kind": "reminder"}
    if _sleep_holding and not _alarm_holding:
        slp = extras.load_sleep()
        return {"key": "sleep:off:" + str(slp.get("wake_at") or "07:00"),
                "label": "режим сна · экран выключен до " + str(slp.get("wake_at") or "07:00"), "kind": "sleep"}
    ast = extras.load_alarms()
    art = ast.get("runtime") or {}
    if _alarm_holding and art.get("active_id"):
        alarm = next((a for a in ast.get("alarms") or [] if str(a.get("id")) == str(art.get("active_id"))), None)
        if alarm:
            variant = alarm.get("animation") if alarm.get("animation") in extras.ALARM_ANIM_IDS else "sun_digits"
            live_t = _now_local().strftime("%H:%M")
            phase = art.get("phase") or "sunrise"
            if phase == "ring":
                return {"key": f"alarm:{art.get('active_id')}:ring:{live_t}:{variant}", "label": f"будильник · {live_t} · звонок", "kind": "alarm"}
            total = max(1, int(alarm.get("sunrise_min", 20) or 20) * 60)
            prog = max(0.0, min(1.0, (now - float(art.get("started_at") or now)) / total))
            return {"key": f"alarm:{art.get('active_id')}:sunrise:{int(prog * 20)}:{live_t}:{variant}",
                    "label": f"будильник · рассвет {live_t}", "kind": "alarm"}
    t = _load_timer()
    if t.get("running") or t.get("paused") or t.get("fired"):
        st = _timer_status()
        key = f"timer:{int(st.get('fired') or 0)}:{int(st.get('running') or 0)}:{int(st.get('paused') or 0)}:{st.get('remaining')}:{st.get('duration')}:{st.get('color')}"
        label = "таймер · 00:00" if st.get("fired") else ("таймер · пауза " if st.get("paused") else "таймер · ") + timers.format_remaining(int(st.get("remaining") or 0))
        return {"key": key, "label": label, "kind": "timer"}
    pst = _pstate()
    if pst.get("active"):
        pid = pst.get("id") or "busy"
        cfg = _load_preset_config()
        d = spresets.DEF_BY_ID.get(pid) or {}
        label = "пресет · ПОМОДОРО" if pid == "busy_timer" else "пресет · " + str(d.get("name") or pid)
        if pid == "busy_timer":
            extra = f"{pst.get('remaining') if pst.get('remaining') is not None else ''}:{int(bool(pst.get('fired')))}:{int(time.time())}"
            if pst.get("fired"):
                extra = f"fired:{int(now // 0.25)}"
            key = f"preset:{pid}:{pst.get('animation')}:{pst.get('speed')}:{pst.get('ends_at')}:{pst.get('next_block_start')}:{pst.get('text')}:{_ui_lang()}:{extra}"
            return {"key": key, "label": label, "kind": "preset"}
        key = f"preset:{pid}:{pst.get('animation')}:{pst.get('speed')}:{cfg.get(pid, {}).get('speed')}:{_ui_lang()}"
        return {"key": key, "label": label, "kind": "preset"}
    clk = _load_clock()
    if clk.get("enabled"):
        style = clk.get("style", "minimal")
        try:
            nm = next((c["name"] for c in clocks.CLOCKS if c["id"] == style), style)
        except Exception:  # noqa: BLE001
            nm = style
        key = f"clock:{style}:{clk.get('color')}:{int(bool(clk.get('h24', True)))}:{_clock_key(style, _now_local())}"
        return {"key": key, "label": f"часы · {nm}", "kind": "clock"}
    wst = weather.load_state()
    if wst.get("active"):
        try:
            fc = await weather.get_forecast(wst["city"])
            cur = fc.get("current") or {}
            label = f"погода · {wst['city'].get('name', '')} · {cur.get('condition', '')} {weather.fmt_temp(cur.get('temp'))}"
            key = "weather:" + weather.forecast_key(fc) + ":" + wst["city"].get("id", "")
        except Exception as e:  # noqa: BLE001
            label = "погода · нет данных"
            key = "weather:error:" + str(e)[:40]
        return {"key": key, "label": label, "kind": "weather"}
    ast_mode = astro.load_state()
    if ast_mode.get("active"):
        city, tz_name = _astro_city_and_tz()
        now_dt = _now_local()
        summary = await asyncio.to_thread(astro.get_summary, city, tz_name, now_dt)
        slot = int(now // 1800)
        moon = summary["moon"]
        label = f"астрономия · {summary['city']['name']} · {moon['name']} ({moon['illum']}%) · день {summary['panel_day']} ({summary['delta']})"
        key = f"astro:{city.get('lat')},{city.get('lon')}:{tz_name}:{summary['date']}:{slot}"
        return {"key": key, "label": label, "kind": "astro"}
    eco_mode = eco.load_state()
    if eco_mode.get("active"):
        city, _ = _astro_city_and_tz()
        summary = await eco.get_summary(city)
        key = "eco:" + eco.summary_key(summary)
        label = f"экология · {summary['city']['name']} · AQI {summary.get('eaqi') if summary.get('eaqi') is not None else '—'} · Kp {summary.get('kp') if summary.get('kp') is not None else '—'}"
        return {"key": key, "label": label, "kind": "eco"}
    sens_mode = ha_mqtt.load_sensors()
    if sens_mode.get("active"):
        cards = [c for c in (sens_mode.get("cards") or []) if c.get("enabled")]
        if cards:
            rotate = max(3, min(60, int(sens_mode.get("rotate_s") or 6)))
            started = float(sens_mode.get("started_at") or 0.0)
            idx = int(max(0.0, now - started) // rotate) % len(cards) if started else 0
            c = cards[idx]
            key = f"sensors:{idx}:{c.get('id')}:{c.get('icon')}:{c.get('line1_value')}:{c.get('line2_value')}:{c.get('line1_color')}:{c.get('line2_color')}"
            return {"key": key, "label": f"датчики · {c.get('name')} · {c.get('line1_value')}", "kind": "sensors"}
    est = extras.load_events()
    en_ev_meta = extras.enabled_events(est.get("items") or [])
    if est.get("active") and en_ev_meta:
        now_dt = _now_local()
        _sync_yearly_events_now(est, now_dt)
        en_ev_meta = extras.enabled_events(est.get("items") or [])
        items = extras.sorted_events(en_ev_meta, now_dt)
        idx = _event_resolve_idx(est, items)
        ev = items[idx]
        phase, val = extras.event_phase(ev, now_dt)
        sub = est.get("sub_stage") or "title"
        if phase == "countdown":
            if sub == "title":
                label = f"событие «{ev['name']}»"
                key = "events:cdtitle:" + "|".join(str(x) for x in (idx, ev["id"], ev["name"], ev.get("color"), est.get("font"), est.get("color")))
            else:
                hh, mm, ss = val // 3600, (val % 3600) // 60, val % 60
                label = f"событие «{ev['name']}» · {hh:02d}:{mm:02d}:{ss:02d}"
                key = f"events:cd:{idx}:{ev['id']}:{val}:{ev.get('icon')}:{ev.get('color')}:{est.get('color')}"
        elif phase == "celebrate":
            label = f"событие «{ev['name']}» · салют!"
            key = "events:cel:" + "|".join(str(x) for x in (idx, ev["id"], ev["name"], ev.get("color"), est.get("font"), est.get("color")))
        else:
            days_val_meta = est.get("stage_val") if est.get("stage_val") is not None else val
            label = f"событие «{ev['name']}» · " + ("прошло" if int(days_val_meta) < 0 else extras.plural_days(int(days_val_meta), _ui_lang()))
            key = f"events:{sub}:" + "|".join(str(x) for x in (
                idx, ev["id"], ev["name"], ev["date"], ev.get("time"), ev["icon"],
                ev.get("color"), est.get("font"), est.get("color"), est.get("duration"),
                int(days_val_meta), _ui_lang(),
            ))
        return {"key": key, "label": label, "kind": "events"}
    fst = extras.load_finance()
    if fst.get("active"):
        items = [it for it in fst.get("items") or [] if it.get("enabled")]
        if items:
            try:
                rates, stale = await extras.finance_rates(fst)
            except Exception:  # noqa: BLE001
                rates, stale = (fst.get("cache") or {}).get("rates") or {}, True
            rotate = max(2, int(fst.get("rotate_s", 5)))
            started = float(fst.get("started_at") or 0)
            idx = int(max(0.0, now - started) // rotate) % len(items) if started else 0
            it = items[idx]
            r = rates.get(it["code"]) or {}
            label = extras.finance_label(it, r.get("price"), r.get("change"))
            key = f"finance:{idx}:{it['code']}:{r.get('price')}:{r.get('change')}:{bool(stale)}:{len(items)}:{started}"
            return {"key": key, "label": label, "kind": "finance"}
    ps = _load_panel_state()
    if isinstance(ps, dict):
        kind = ps.get("kind")
        if kind == "scene":
            sid = ps.get("id", "matrix")
            sp = int(_load_settings().get("speed", 25))
            if sid in presets.DYNAMIC and _load_scene().get("active") and _load_scene().get("id") == sid:
                seed = int(_load_scene().get("seed") or 1)
            else:
                seed = 1
            key = f"scene:{sid}:{sp}:{seed}"
            nm = next((c["name"] for c in presets.SCENES if c["id"] == sid), sid)
            return {"key": key, "label": f"сцена «{nm}»", "kind": "scene"}
        if kind == "text":
            payload = ps.get("payload") or {}
            speed = int(_load_settings().get("speed", 25))
            key = "text:" + json.dumps({**payload, "speed": speed}, ensure_ascii=False, sort_keys=True)
            return {"key": key, "label": "текст · " + str(payload.get("text") or "")[:22], "kind": "text"}
        if kind == "pixels":
            key = "pixels:" + json.dumps(ps.get("pixels") or {}, sort_keys=True)
            return {"key": key, "label": "рисунок", "kind": "pixels"}
    if extras.load_playlist().get("active"):
        st = extras.load_playlist()
        idx = int(st.get("current", 0)) % max(1, len(st.get("steps") or [1]))
        step = (st.get("steps") or [{}])[idx]
        return {"key": f"playlist:{idx}:{step.get('type')}:{step.get('id')}", "label": f"плейлист · шаг {idx + 1}", "kind": "playlist"}
    return {"key": "idle:black", "label": "нет активного режима", "kind": "idle"}


async def _live_panel_meta() -> dict:
    """Short mode label for the preview badge + full key/kind for sprite refresh."""
    meta = await _live_panel_meta_raw()
    kind = meta.get("kind")
    if _notify_active:
        label = "Уведомление"
    elif _reminder_active:
        label = "Напоминание"
    elif _alarm_holding:
        label = "Будильник"
    elif _sleep_holding:
        label = "Режим сна"
    elif extras.load_playlist().get("active"):
        label = "Плейлист"
    else:
        label = {
            "timer": "Таймер",
            "preset": "Пресет",
            "clock": "Часы",
            "weather": "Погода",
            "astro": "Астрономия",
            "eco": "Экология",
            "sensors": "Датчики",
            "notify": "Уведомление",
            "events": "События",
            "finance": "Финансы",
            "scene": "Сцена",
            "text": "Текст",
            "pixels": "Пиксели",
            "playlist": "Плейлист",
            "idle": "Нет режима",
        }.get(kind, "Превью")
    meta["label"] = label
    return meta


async def _live_panel_sprite() -> tuple[bytes, int, int, str]:
    """Build the actual current panel content as a horizontal PNG sprite (frames, interval, label)."""
    w, h = await bridge.panel_size()
    w, h = int(w), int(h)
    now = time.time()
    if _notify_active and isinstance(_notify_active.get("media"), dict):
        m = _notify_active["media"]
        return m["sprite"], m["frames"], m["interval_ms"], m["label"]
    if _reminder_active:
        st = extras.load_reminders()
        item = next((it for it in st.get("items") or [] if str(it.get("id")) == str(_reminder_active.get("id"))), None)
        if item:
            media = await asyncio.to_thread(extras.build_reminder_media, item, st.get("font", kfonts.DEFAULT_FONT))
            return media["sprite"], media["frames"], media["interval_ms"], "напоминание · " + str(item.get("text") or "")[:24]
    ast = extras.load_alarms()
    art = ast.get("runtime") or {}
    if _alarm_holding and art.get("active_id"):
        alarm = next((a for a in ast.get("alarms") or [] if str(a.get("id")) == str(art.get("active_id"))), None)
        if alarm:
            variant = alarm.get("animation") if alarm.get("animation") in extras.ALARM_ANIM_IDS else "sun_digits"
            live_t = _now_local().strftime("%H:%M")
            phase = art.get("phase") or "sunrise"
            is_ring = (phase == "ring")
            if is_ring:
                prog, label = 1.0, f"будильник · {live_t} · звонок"
            else:
                total = max(1, int(alarm.get("sunrise_min", 20) or 20) * 60)
                prog = max(0.0, min(1.0, (now - float(art.get("started_at") or now)) / total))
                label = f"будильник · рассвет {live_t}"
            media = await asyncio.to_thread(extras.build_alarm_loop_media, variant, prog, live_t, is_ring)
            return media["sprite"], media["frames"], media["interval_ms"], label
    t = _load_timer()
    if t.get("running") or t.get("paused") or t.get("fired"):
        st = _timer_status()
        color = str(st.get("color") or "ff453a").lstrip("#")[:6]
        if st.get("fired"):
            frames = []
            for on in (True, False):
                png = timers.frame_png("fired", color=color, w=w, h=h, blink_on=on)
                frames.append(Image.open(io.BytesIO(png)).convert("RGB"))
            return await asyncio.to_thread(extras._sprite_png, frames), len(frames), 250, "таймер · 00:00"
        png = timers.frame_png("running", remaining=int(st.get("remaining") or 0), duration=max(1, int(st.get("duration") or 1)),
                               color=color, w=w, h=h, blink_on=True)
        img = Image.open(io.BytesIO(png)).convert("RGB")
        return await asyncio.to_thread(extras._sprite_png, [img]), 1, 0, "таймер · " + timers.format_remaining(int(st.get("remaining") or 0))
    pst = _pstate()
    if pst.get("active"):
        pid = pst.get("id") or "busy"
        cfg = _load_preset_config()
        pfont = kfonts.normalize_font(pst.get("font") or cfg.get(pid, {}).get("font"))
        d = spresets.DEF_BY_ID.get(pid) or {}
        if pid == "busy_timer":
            color = d.get("color", "ff453a")
            if pst.get("fired"):
                frames = [Image.open(io.BytesIO(spresets.fired_png(color, bool(on), 64, 16))).convert("RGB") for on in (True, False)]
                return await asyncio.to_thread(extras._sprite_png, frames), 2, 250, "пресет · ПОМОДОРО · 00:00"
            total = max(1, int(pst.get("total") or 1))
            remaining = max(0, int(math.ceil(float(pst.get("ends_at") or now) - now)))
            elapsed = max(0.0, now - float(pst.get("started_at") or now))
            text = str(pst.get("text") or "").strip()
            if text in ("", "ЗАНЯТ", "BUSY"):
                text = spresets.preset_text("busy_timer", _ui_lang())
            data, _n, _iv = spresets.build_timed_block(remaining, total, color, pst.get("animation", "static"),
                                                        int(pst.get("speed", 0) or 0), elapsed, seconds=1, text=text, font=pfont)
            frames, iv = _decode_gif_frames(data)
            return await asyncio.to_thread(extras._sprite_png, frames), len(frames), iv, "пресет · ПОМОДОРО · " + timers.format_remaining(remaining)
        text = spresets.preset_text(pid, _ui_lang())
        data = spresets.build_status_gif(text, d.get("color", "ff453a"), pst.get("animation", "static"),
                                         int(pst.get("speed", 0) or 0), font=pfont)
        frames, iv = _decode_gif_frames(data)
        return await asyncio.to_thread(extras._sprite_png, frames), len(frames), iv, "пресет · " + str(d.get("name") or pid)
    clk = _load_clock()
    if clk.get("enabled"):
        style = clk.get("style", "minimal")
        color = str(clk.get("color") or "00ff88").lstrip("#")[:6]
        png = clocks.frame_png(style, _now_local(), w, h, color, bool(clk.get("h24", True)), _ui_lang())
        img = Image.open(io.BytesIO(png)).convert("RGB")
        nm = next((c["name"] for c in clocks.CLOCKS if c["id"] == style), style)
        return await asyncio.to_thread(extras._sprite_png, [img]), 1, 0, f"часы · {nm}"
    wst = weather.load_state()
    if wst.get("active"):
        try:
            fc = await weather.get_forecast(wst["city"])
            media = await asyncio.to_thread(weather.build_media, fc, weather.clamp_screen_sec(wst.get("screen_sec")))
            cur = fc.get("current") or {}
            label = f"погода · {wst['city'].get('name', '')} · {cur.get('condition', '')} {weather.fmt_temp(cur.get('temp'))}"
            return media["sprite"], media["frames"], media["interval_ms"], label
        except Exception:  # noqa: BLE001
            pass
    ast_mode = astro.load_state()
    if ast_mode.get("active"):
        city, tz_name = _astro_city_and_tz()
        media = await asyncio.to_thread(astro.build_media, city, tz_name, _now_local(), _ui_lang(), astro.clamp_screen_sec(ast_mode.get("screen_sec")))
        return media["sprite"], media["frames"], media["interval_ms"], media["label"]
    eco_mode = eco.load_state()
    if eco_mode.get("active"):
        city, _ = _astro_city_and_tz()
        summary = await eco.get_summary(city)
        media = await asyncio.to_thread(eco.build_media_from_summary, summary)
        return media["sprite"], media["frames"], media["interval_ms"], media["label"]
    sens_mode = ha_mqtt.load_sensors()
    if sens_mode.get("active"):
        cards = [c for c in (sens_mode.get("cards") or []) if c.get("enabled")]
        if cards:
            rotate = max(3, min(60, int(sens_mode.get("rotate_s") or 6)))
            started = float(sens_mode.get("started_at") or 0.0)
            idx = int(max(0.0, now - started) // rotate) % len(cards) if started else 0
            c = cards[idx]
            smedia = await asyncio.to_thread(ha_mqtt.build_sensor_media, c)
            return smedia["sprite"], smedia["frames"], smedia["interval_ms"], f"датчики · {c.get('name')}"
    est = extras.load_events()
    en_ev_sp = extras.enabled_events(est.get("items") or [])
    if est.get("active") and en_ev_sp:
        global _live_event_cd_memo
        now_dt = _now_local()
        _sync_yearly_events_now(est, now_dt)
        en_ev_sp = extras.enabled_events(est.get("items") or [])
        items = extras.sorted_events(en_ev_sp, now_dt)
        idx = _event_resolve_idx(est, items)
        ev = items[idx]
        lang = _ui_lang()
        phase, val = extras.event_phase(ev, now_dt)
        sub = est.get("sub_stage") or "title"

        def _put_live_sprite(ck: str, res_tuple: tuple[bytes, int, int, str]):
            _live_event_sprite_cache[ck] = res_tuple
            while len(_live_event_sprite_cache) > 16:
                _live_event_sprite_cache.pop(next(iter(_live_event_sprite_cache)))
            return res_tuple

        if phase == "countdown" and sub != "title":
            cd_k = f"{ev.get('id')}:{val}:{ev.get('icon')}:{ev.get('color')}:{est.get('color')}:{est.get('font')}"
            hh, mm, ss = val // 3600, (val % 3600) // 60, val % 60
            label = f"событие «{ev['name']}» · {hh:02d}:{mm:02d}:{ss:02d}"
            if _live_event_cd_memo[0] == cd_k and _live_event_cd_memo[1]:
                return _live_event_cd_memo[1], 1, 0, label
            png = await asyncio.to_thread(
                lambda: extras._encode_png(extras.render_event_countdown_frame(ev, est, val))
            )
            _live_event_cd_memo = (cd_k, png)
            return png, 1, 0, label
        if phase == "celebrate":
            ck = f"cel:{ev.get('id')}:{ev.get('name')}:{ev.get('color')}:{est.get('color')}:{est.get('font')}:{lang}"
            hit = _live_event_sprite_cache.get(ck)
            if hit is not None:
                return hit
            media = await asyncio.to_thread(extras.build_event_celebrate_media, ev, est, lang)
            return _put_live_sprite(ck, (media["sprite"], media["frames"], media["interval_ms"], media["label"]))
        if sub == "title":
            ck = f"ttl:{ev.get('id')}:{ev.get('name')}:{ev.get('color')}:{est.get('color')}:{est.get('font')}:{est.get('duration')}:{lang}"
            hit = _live_event_sprite_cache.get(ck)
            if hit is not None:
                return hit
            if extras.event_title_mask(est, ev.get("name") or "").width <= extras.W:
                png = await asyncio.to_thread(lambda: extras._encode_png(extras.render_event_title_frame(ev, est)))
                return _put_live_sprite(ck, (png, 1, 0, f"событие «{ev.get('name') or ''}»"))
            media = await asyncio.to_thread(extras.build_event_title_only_media, ev, est, False, lang)
            return _put_live_sprite(ck, (media["sprite"], media["frames"], media["interval_ms"], media["label"]))
        days_val = est.get("stage_val")
        if days_val is None:
            days_val = val
        ck = f"full:{sub}:{ev.get('id')}:{ev.get('name')}:{int(days_val)}:{ev.get('icon')}:{ev.get('color')}:{est.get('color')}:{est.get('font')}:{est.get('duration')}:{lang}"
        hit = _live_event_sprite_cache.get(ck)
        if hit is not None:
            return hit
        media = await asyncio.to_thread(
            extras.build_event_full_days_media, ev, est, int(days_val), False, lang, False, True,
        )
        return _put_live_sprite(
            ck,
            (media["sprite"], media["sprite_frames"], media["sprite_interval_ms"], media["label"]),
        )
    fst = extras.load_finance()
    if fst.get("active"):
        items = [it for it in fst.get("items") or [] if it.get("enabled")]
        if items:
            try:
                rates, stale = await extras.finance_rates(fst)
            except Exception:  # noqa: BLE001
                rates, stale = (fst.get("cache") or {}).get("rates") or {}, True
            rotate = max(2, int(fst.get("rotate_s", 5)))
            started = float(fst.get("started_at") or 0)
            idx = int(max(0.0, now - started) // rotate) % len(items) if started else 0
            it = items[idx]
            r = rates.get(it["code"]) or {}
            fmedia = await asyncio.to_thread(extras.build_finance_media, it, r.get("price"), r.get("change"), stale)
            return fmedia["sprite"], fmedia["frames"], fmedia["interval_ms"], fmedia["label"]
    ps = _load_panel_state()
    if isinstance(ps, dict):
        kind = ps.get("kind")
        if kind == "scene":
            sid = ps.get("id", "matrix")
            sp = int(_load_settings().get("speed", 25))
            seed = 1
            if sid in presets.DYNAMIC and _load_scene().get("active") and _load_scene().get("id") == sid:
                seed = int(_load_scene().get("seed") or 1)
            out = presets.build_scene(sid, w, h, sp, seed)
            nm = next((c["name"] for c in presets.SCENES if c["id"] == sid), sid)
            if out["ext"] == "png":
                img = Image.open(io.BytesIO(out["data"])).convert("RGB")
                return await asyncio.to_thread(extras._sprite_png, [img]), 1, 0, f"сцена «{nm}»"
            frames, iv = _decode_gif_frames(out["data"])
            return await asyncio.to_thread(extras._sprite_png, frames), len(frames), iv, f"сцена «{nm}»"
        if kind == "text":
            payload = dict(ps.get("payload") or {})
            payload["speed"] = int(_load_settings().get("speed", 25))
            res = await _text_live_frames(payload)
            if res:
                frames, iv, label = res
                return await asyncio.to_thread(extras._sprite_png, frames), len(frames), iv, label
            raise HTTPException(409, "text preview unavailable")
        if kind == "pixels":
            png = imaging.pixels_to_png(ps.get("pixels") or {}, w, h)
            img = Image.open(io.BytesIO(png)).convert("RGB")
            return await asyncio.to_thread(extras._sprite_png, [img]), 1, 0, "рисунок"
    plst = extras.load_playlist()
    if plst.get("active") and plst.get("steps"):
        step = plst["steps"][int(plst.get("current", 0)) % len(plst["steps"])]
        return await asyncio.to_thread(extras._sprite_png, [Image.new("RGB", (w, h), (0, 0, 0))]), 1, 0, f"плейлист · {step.get('type')}"
    return await asyncio.to_thread(extras._sprite_png, [Image.new("RGB", (w, h), (0, 0, 0))]), 1, 0, "нет активного режима"


@app.get("/api/modes/status")
async def modes_status():
    clk = _load_clock()
    est_ms = extras.load_events()
    return {
        "clock": bool(clk.get("enabled")),
        "playlist": bool(extras.load_playlist().get("active")),
        "events": bool(est_ms.get("active") and extras.enabled_events(est_ms.get("items"))),
        "finance": bool(extras.load_finance().get("active")),
        "weather": bool(weather.load_state().get("active")),
        "astro": bool(astro.load_state().get("active")),
        "eco": bool(eco.load_state().get("active")),
        "sensors": bool(ha_mqtt.load_sensors().get("active")),
    }


@app.get("/api/backup")
async def backup_export():
    """Export all user configurations, pixel art gallery, events, alarms & playlists as one JSON file."""
    now_dt = _now_local()
    sst = _load_settings()
    clk = _load_clock()
    wst = weather.load_state()
    ast_m = astro.load_state()
    pst = _load_preset_config()
    est = _sync_yearly_events_now(extras.load_events(), now_dt)
    rst = extras.load_reminders()
    fst = extras.load_finance()
    alst = extras.load_alarms()
    slp = extras.load_sleep()
    plst = extras.load_playlist()
    pgal = extras.load_pixel_gallery()

    bridge_st = {}
    bpath = DATA_DIR / "bridge_state.json"
    try:
        if bpath.is_file():
            bridge_st = json.loads(bpath.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        bridge_st = {}

    bundle = {
        "kled_backup": 1,
        "version": APP_VERSION,
        "exported_at": now_dt.isoformat(),
        "data": {
            "settings": {k: sst.get(k) for k in ("tz", "brightness", "power", "speed", "flip", "lang")},
            "clock": {k: clk.get(k) for k in ("enabled", "style", "color", "h24")},
            "weather": {"city": wst.get("city"), "active": bool(wst.get("active")),
                        "screen_sec": weather.clamp_screen_sec(wst.get("screen_sec"))},
            "astro": {"active": bool(ast_m.get("active")),
                      "screen_sec": astro.clamp_screen_sec(ast_m.get("screen_sec"))},
            "eco": {"active": bool(eco.load_state().get("active"))},
            "sensors": ha_mqtt.load_sensors(),
            "mqtt": ha_mqtt.load_mqtt_config(),
            "presets": pst,
            "events": {
                "font": est.get("font", "pixel"),
                "color": est.get("color", "ffb020"),
                "duration": est.get("duration", 8),
                "countdown_lead_min": est.get("countdown_lead_min", extras.EVENT_DEFAULT_COUNTDOWN_LEAD_MIN),
                "active": bool(est.get("active") and extras.enabled_events(est.get("items"))),
                "items": est.get("items") or [],
            },
            "reminders": {"font": rst.get("font", "pixel"), "items": rst.get("items") or []},
            "finance": {
                "rotate_s": fst.get("rotate_s", 5),
                "refresh_min": fst.get("refresh_min", 10),
                "active": bool(fst.get("active")),
                "items": [{"id": it.get("id"), "enabled": bool(it.get("enabled"))} for it in (fst.get("items") or [])],
            },
            "alarms": {
                "enabled": bool(alst.get("enabled", True)),
                "alarms": alst.get("alarms") or [],
            },
            "sleep": {
                "enabled": bool(slp.get("enabled", True)),
                "sleep_at": slp.get("sleep_at", "00:30"),
                "wake_at": slp.get("wake_at", "07:00"),
                "days": slp.get("days") if isinstance(slp.get("days"), list) else [0, 1, 2, 3, 4, 5, 6],
                "dim_min": int(slp.get("dim_min", 0) or 0),
                "restore_last": bool(slp.get("restore_last", True)),
            },
            "playlist": {"active": bool(plst.get("active")), "steps": plst.get("steps") or []},
            "pixel_gallery": {"items": pgal.get("items") or []},
            "bridge_state": bridge_st if isinstance(bridge_st, dict) else {},
        },
    }
    fname = f"kled-backup-{now_dt.strftime('%Y-%m-%d')}.json"
    raw = json.dumps(bundle, ensure_ascii=False, indent=2).encode("utf-8")
    return Response(
        content=raw,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-cache",
        },
    )


@app.post("/api/backup")
async def backup_import(file: UploadFile = File(...)):
    """Restore a full kLed JSON backup in one click."""
    raw_bytes = await file.read()
    try:
        bundle = json.loads(raw_bytes.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"файл не является корректным JSON: {e}")
    if not isinstance(bundle, dict) or not isinstance(bundle.get("data"), dict):
        raise HTTPException(400, "некорректный формат бэкапа kLed (нет секции data)")
    data = bundle["data"]

    if isinstance(data.get("settings"), dict):
        s_in = data["settings"]
        sst = _load_settings()
        if isinstance(s_in.get("tz"), str) and s_in["tz"] in available_timezones():
            sst["tz"] = s_in["tz"]
        if s_in.get("brightness") is not None:
            sst["brightness"] = max(1, min(100, int(s_in["brightness"])))
        if s_in.get("speed") is not None:
            sst["speed"] = max(0, min(100, int(s_in["speed"])))
        if s_in.get("power") is not None:
            sst["power"] = bool(s_in["power"])
        if s_in.get("flip") is not None:
            sst["flip"] = bool(s_in["flip"])
        if isinstance(s_in.get("lang"), str):
            sst["lang"] = extras.normalize_lang(s_in["lang"])
        _save_settings(sst)

    if isinstance(data.get("pixel_gallery"), dict):
        extras._state_save(extras.PIXEL_GALLERY_FILE, data["pixel_gallery"])
        pgal = extras.load_pixel_gallery()
        extras.save_pixel_gallery(pgal)
    else:
        pgal = extras.load_pixel_gallery()

    if isinstance(data.get("presets"), dict):
        _save_preset_config(_preset_merge_config(data["presets"]))

    if isinstance(data.get("weather"), dict):
        wst = weather.load_state()
        if isinstance(data["weather"].get("city"), dict):
            wst["city"] = data["weather"]["city"]
        if "active" in data["weather"]:
            wst["active"] = bool(data["weather"]["active"])
        if data["weather"].get("screen_sec") is not None:
            wst["screen_sec"] = weather.clamp_screen_sec(data["weather"].get("screen_sec"))
        wst["last_key"] = ""
        wst["last_attempt"] = 0
        weather.save_state(wst)

    if isinstance(data.get("astro"), dict):
        ast_m = astro.load_state()
        if "active" in data["astro"]:
            ast_m["active"] = bool(data["astro"]["active"])
        if data["astro"].get("screen_sec") is not None:
            ast_m["screen_sec"] = astro.clamp_screen_sec(data["astro"].get("screen_sec"))
        ast_m["last_key"] = ""
        ast_m["last_attempt"] = 0
        astro.save_state(ast_m)

    if isinstance(data.get("eco"), dict):
        ec_m = eco.load_state()
        if "active" in data["eco"]:
            ec_m["active"] = bool(data["eco"]["active"])
        ec_m["last_key"] = ""
        ec_m["last_attempt"] = 0
        eco.save_state(ec_m)

    if isinstance(data.get("sensors"), dict):
        ha_mqtt.save_sensors(data["sensors"])
        sst_s = ha_mqtt.load_sensors()
        sst_s["last_key"] = ""
        ha_mqtt.save_sensors(sst_s)

    if isinstance(data.get("mqtt"), dict):
        ha_mqtt.save_mqtt_config(data["mqtt"])
        mc = ha_mqtt.load_mqtt_config()
        ha_mqtt.save_mqtt_config(mc)
        asyncio.create_task(ha_mqtt.mqtt_bridge.restart())

    if isinstance(data.get("clock"), dict):
        c_in = data["clock"]
        clk = _load_clock()
        if c_in.get("style") in clocks.CLOCK_IDS:
            clk["style"] = c_in["style"]
        if c_in.get("color"):
            clk["color"] = str(c_in["color"]).lstrip("#")[:6]
        if "h24" in c_in:
            clk["h24"] = bool(c_in["h24"])
        if "enabled" in c_in:
            clk["enabled"] = bool(c_in["enabled"])
        clk["last_key"] = ""
        clk["last_attempt"] = 0
        _save_clock(clk)

    if isinstance(data.get("events"), dict):
        est = extras.load_events()
        est.update({
            k: data["events"][k]
            for k in ("font", "color", "duration", "countdown_lead_min", "items", "active")
            if k in data["events"]
        })
        extras._state_save(extras.EVENTS_FILE, est)
        est = extras.load_events()
        extras.sync_yearly_event_dates(est, _now_local())
        if not extras.enabled_events(est.get("items") or []):
            est["active"] = False
        est["last_key"] = ""
        est["last_attempt"] = 0
        est["shown_at"] = 0.0
        extras.save_events(est)
        _reset_event_prefetch_cache()
    else:
        est = extras.load_events()

    if isinstance(data.get("reminders"), dict):
        rst = extras.load_reminders()
        rst.update({k: data["reminders"][k] for k in ("font", "items") if k in data["reminders"]})
        extras._state_save(extras.REMINDERS_FILE, rst)
        rst = extras.load_reminders()
        extras.save_reminders(rst)
    else:
        rst = extras.load_reminders()

    if isinstance(data.get("finance"), dict):
        f_in = data["finance"]
        fst = extras.load_finance()
        if "rotate_s" in f_in:
            fst["rotate_s"] = max(2, min(60, int(f_in["rotate_s"] or 5)))
        if "refresh_min" in f_in:
            fst["refresh_min"] = max(1, min(240, int(f_in["refresh_min"] or 10)))
        if "active" in f_in:
            fst["active"] = bool(f_in["active"])
        if isinstance(f_in.get("items"), list):
            en_map = {str(x.get("id")): bool(x.get("enabled")) for x in f_in["items"] if isinstance(x, dict)}
            for it in fst.get("items") or []:
                if it.get("id") in en_map:
                    it["enabled"] = en_map[it["id"]]
        fst["last_key"] = ""
        extras.save_finance(fst)

    legacy_night = {}
    if isinstance(data.get("alarms"), dict):
        a_in = data["alarms"]
        for k in ("night_off", "night_start", "night_end"):
            if k in a_in:
                legacy_night[k] = a_in[k]
    if isinstance(data.get("sleep"), dict):
        sl_base = extras.load_sleep()
        sl_new = _normalize_sleep_state(data["sleep"], sl_base)
        sl_new["runtime"] = dict(extras.SLEEP_DEFAULT["runtime"])
        extras.save_sleep(sl_new)
    elif legacy_night:
        sl_base = extras.load_sleep()
        legacy_payload = {"days": [0, 1, 2, 3, 4, 5, 6], "dim_min": 0, "restore_last": True}
        if "night_off" in legacy_night:
            legacy_payload["enabled"] = bool(legacy_night["night_off"])
        if isinstance(legacy_night.get("night_start"), str):
            legacy_payload["sleep_at"] = legacy_night["night_start"]
        if isinstance(legacy_night.get("night_end"), str):
            legacy_payload["wake_at"] = legacy_night["night_end"]
        sl_new = _normalize_sleep_state(legacy_payload, sl_base)
        sl_new["runtime"] = dict(extras.SLEEP_DEFAULT["runtime"])
        extras.save_sleep(sl_new)
    if isinstance(data.get("alarms"), dict):
        await alarms_put(data["alarms"])
    alst = extras.load_alarms()

    if isinstance(data.get("playlist"), dict):
        plst = extras.load_playlist()
        if isinstance(data["playlist"].get("steps"), list):
            plst["steps"] = data["playlist"]["steps"]
        if "active" in data["playlist"]:
            plst["active"] = bool(data["playlist"]["active"])
        plst["step_started_at"] = 0
        extras._state_save(extras.PLAYLIST_FILE, plst)
        plst = extras.load_playlist()
        extras.save_playlist(plst)
    else:
        plst = extras.load_playlist()

    asyncio.create_task(_sync_alarms_to_gateway(force=True))
    asyncio.create_task(_sync_sleep_to_gateway(force=True))
    try:
        await _sleep_tick(force=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        await _apply_saved_hardware()
        await _restore_last_content(immediate=True)
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "summary": {
            "pixels": len(pgal.get("items") or []),
            "events": len(est.get("items") or []),
            "alarms": len(alst.get("alarms") or []),
            "reminders": len(rst.get("items") or []),
            "playlist": len(plst.get("steps") or []),
        },
    }


@app.get("/api/panel/live")
async def panel_live_meta(have: str = ""):
    meta = await _live_panel_meta()
    k = str(meta.get("key") or "")
    kind = meta.get("kind")
    meta["fast"] = bool(
        k.startswith("events:cd")
        or kind == "timer"
        or (kind == "clock" and k.count(":") >= 3)
        or (kind == "preset" and "busy_timer" in k)
    )
    # Inline 1-frame 64x16 PNG (~260 bytes) when key changed on fast 1 Hz modes so the browser
    # updates in a single HTTP roundtrip without waiting for a second /api/panel/live/sprite fetch.
    if k and k != have and (k.startswith("events:cd") or kind in ("clock", "timer", "finance")):
        try:
            sprite, frames, iv, _ = await _live_panel_sprite()
            if frames == 1:
                meta["sprite_b64"] = base64.b64encode(sprite).decode("ascii")
                meta["frames"] = 1
                meta["interval"] = iv
        except Exception:  # noqa: BLE001
            pass
    return meta


@app.get("/api/panel/live/sprite")
async def panel_live_sprite():
    try:
        sprite, frames, iv, label = await _live_panel_sprite()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"live preview unavailable: {e}")
    return Response(content=sprite, media_type="image/png", headers={
        "X-Frames": str(frames), "X-Interval": str(iv),
        "Cache-Control": "no-cache",
    })


# --------------------------------------------------------------------------- auto reconnect / restore

_panel_ready: bool | None = None
_restore_lock = asyncio.Lock()
_splash_until = 0.0
_splash_gen = 0
_after_connect_task: asyncio.Task | None = None


def _splash_active() -> bool:
    return _alarm_holding or _sleep_holding or time.time() < _splash_until


def _cancel_connect_splash() -> None:
    global _splash_until, _splash_gen
    _splash_gen += 1
    _splash_until = 0.0


def _start_overlay(seconds: float = 0.0) -> int:
    """Hold background tickers off for ``seconds`` while a splash/overlay owns the panel."""
    global _splash_until, _splash_gen
    _splash_gen += 1
    _splash_until = time.time() + max(0.0, float(seconds))
    return _splash_gen


def _end_overlay(gen: int) -> None:
    global _splash_until
    if _splash_gen == gen:
        _splash_until = 0.0


async def _stop_after_connect() -> None:
    """Cancel an in-flight connect splash flow (e.g. the user pressed «Отключить»)."""
    global _after_connect_task
    _cancel_connect_splash()
    t = _after_connect_task
    if t is not None and not t.done():
        t.cancel()
        try:
            await t
        except BaseException:  # noqa: BLE001
            pass
    _after_connect_task = None


def _schedule_after_connect() -> None:
    global _after_connect_task
    if _after_connect_task is not None and not _after_connect_task.done():
        _after_connect_task.cancel()
    _after_connect_task = asyncio.create_task(_after_connect_flow())


async def _after_connect_flow() -> None:
    """Right after connecting: play the splash animation, then restore saved hardware and content."""
    global _splash_until, _splash_gen
    try:
        if _alarm_holding or _sleep_holding:
            return
        mode, _ = extras.sleep_window_state(_now_local(), extras.load_sleep())
        if mode in ("off", "dim"):
            return
    except Exception:  # noqa: BLE001
        pass
    gen = _splash_gen + 1
    _splash_gen = gen
    st = _load_settings()
    anim = connect_splash.build_splash()
    show = bool(st.get("power", True))
    _splash_until = time.time() + (float(anim["duration_s"]) if show else 0.0)
    try:
        await _apply_saved_hardware(brightness_min=connect_splash.MIN_BRIGHTNESS if show else None)
        if show:
            try:
                await bridge.call("POST", "/gif",
                                  files={"file": ("connect.gif", anim["gif"], "image/gif")},
                                  data={"speed": "600", "raw": "true"})
            except bridge.BridgeError:
                pass
            await asyncio.sleep(float(anim["duration_s"]))
            if _splash_gen != gen:
                return
            try:
                bst = await bridge.status()
            except bridge.BridgeError:
                bst = {}
            if not bst.get("connected"):
                return
        if _splash_gen != gen:
            return
        _splash_until = 0.0
        await _apply_saved_hardware()
        await _restore_last_content()
    finally:
        if _splash_gen == gen:
            _splash_until = 0.0


async def _apply_saved_hardware(brightness_min: int | None = None) -> None:
    """Re-apply timezone, brightness and power after the panel (re)connects."""
    st = _load_settings()
    level = int(st["brightness"])
    if brightness_min is not None and st.get("power", True):
        level = max(level, int(brightness_min))
    for path, payload in (
        ("/time", {"tz_name": st["tz"]}),
        ("/brightness", {"level": level}),
        ("/power", {"on": bool(st["power"])}),
        ("/flip", {"flip": bool(st.get("flip", False))}),
    ):
        try:
            await bridge.post_json(path, payload)
        except bridge.BridgeError:
            pass


async def _restore_last_content(immediate: bool = False) -> None:
    """After a panel reboot/reconnect bring back whatever was on the panel last.

    Priority: active timer -> active preset -> enabled clock -> last panel_state content.
    Timers/clock/presets are pushed by their own tickers; we only reset their keys here so
    the next tick re-sends immediately. Text/scenes/pixels are restored directly.
    With ``immediate=True`` the timer/preset/clock branch is pushed right here (used when
    disconnecting, since no ticker will run after BLE is released).
    """
    async with _restore_lock:
        t = _load_timer()
        if t.get("running") or t.get("paused") or t.get("fired"):
            t["last_key"] = ""
            t["last_attempt"] = 0
            _save_timer(t)
            if immediate:
                await _push_timer()
            return
        pst = _pstate()
        if pst.get("active"):
            if pst.get("id") == "busy_timer":
                now = time.time()
                pst["next_block_start"] = now
                pst["next_push_at"] = now
                pst["last_push"] = 0
                pst["last_attempt"] = 0
                pst["last_key"] = ""
                pst["last_conn_check"] = 0
                pst["was_connected"] = False
            else:
                pst["last_push"] = 0
                pst["last_conn_check"] = 0
                pst["was_connected"] = False
            _save_pstate(pst)
            if immediate:
                await _preset_tick()
            return
        clk = _load_clock()
        if clk.get("enabled"):
            clk["last_key"] = ""
            clk["last_attempt"] = 0
            _save_clock(clk)
            if immediate:
                await _push_clock(force=True)
            return
        wst = weather.load_state()
        if wst.get("active"):
            wst["last_key"] = ""
            wst["last_attempt"] = 0
            weather.save_state(wst)
            if immediate:
                await _push_weather(force=True)
            return
        ast_m = astro.load_state()
        if ast_m.get("active"):
            ast_m["last_key"] = ""
            ast_m["last_attempt"] = 0
            astro.save_state(ast_m)
            if immediate:
                await _push_astro(force=True)
            return
        ec_m = eco.load_state()
        if ec_m.get("active"):
            ec_m["last_key"] = ""
            ec_m["last_attempt"] = 0
            eco.save_state(ec_m)
            if immediate:
                await _push_eco(force=True)
            return
        sens_m = ha_mqtt.load_sensors()
        if sens_m.get("active"):
            sens_m["last_key"] = ""
            sens_m["last_attempt"] = 0
            ha_mqtt.save_sensors(sens_m)
            if immediate:
                await _push_sensors(force=True)
            return
        est = _sync_yearly_events_now(extras.load_events())
        if est.get("active") and extras.enabled_events(est.get("items") or []):
            est["last_key"] = ""
            est["last_attempt"] = 0
            est["shown_at"] = 0.0
            extras.save_events(est)
            if immediate:
                await _push_events(force=True)
            return
        fst = extras.load_finance()
        if fst.get("active"):
            fst["last_key"] = ""
            fst["last_attempt"] = 0
            extras.save_finance(fst)
            if immediate:
                await _push_finance(force=True)
            return
        plst = extras.load_playlist()
        if plst.get("active") and plst.get("steps"):
            # Underlying clock/weather/events/finance/preset steps were handled above;
            # scene steps live directly in panel_state and need a forced re-upload here.
            cur = plst["current"] % len(plst["steps"])
            step = plst["steps"][cur]
            if step.get("type") in ("scene", "pixels"):
                await _playlist_activate(step, force=True, ignore_gate=True)
            return
        ps = _load_panel_state()
        if not ps or not isinstance(ps, dict):
            return
        if ps.get("kind") == "text" and (ps.get("payload") or {}).get("once"):
            return  # one-shot text has already finished; do not replay it after reconnect
        await _restore_previous_mode(ps)


async def _reconnect_ticker() -> None:
    """Watch the bridge: when the panel comes online, sync hardware and restore last mode."""
    global _panel_ready
    while True:
        try:
            st = await bridge.status()
            conn = bool(st.get("connected"))
        except bridge.BridgeError:
            conn = False
        except Exception:  # noqa: BLE001
            conn = False
        if conn and _panel_ready is not True:
            _panel_ready = True
            _schedule_after_connect()
        elif not conn:
            _panel_ready = False
            if _splash_active():
                _cancel_connect_splash()
        await asyncio.sleep(1.5)


# --------------------------------------------------------------------------- static frontend

@app.middleware("http")
async def _no_cache_static(request, call_next):
    resp = await call_next(request)
    path = request.url.path
    if path == "/" or path in ("/manifest.webmanifest", "/service-worker.js"):
        resp.headers["Cache-Control"] = "no-cache"
    elif path.startswith("/static/"):
        ver = request.query_params.get("version") or request.query_params.get("v")
        if ver == ASSET_VERSION:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            resp.headers["Cache-Control"] = "no-cache"
    return resp


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
async def index():
    html = _render_web_template((WEB_DIR / "index.html").read_text(encoding="utf-8"))
    return Response(content=html, media_type="text/html; charset=utf-8")


@app.get("/manifest.webmanifest")
async def web_manifest():
    txt = _render_web_template((WEB_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    return Response(content=txt, media_type="application/manifest+json")


@app.get("/service-worker.js")
async def service_worker():
    js = _render_web_template((WEB_DIR / "service-worker.js").read_text(encoding="utf-8"))
    return Response(content=js, media_type="application/javascript",
                    headers={"Service-Worker-Allowed": "/"})


@app.get("/favicon.ico")
async def favicon():
    return FileResponse(WEB_DIR / "icons" / "favicon.ico", media_type="image/x-icon")

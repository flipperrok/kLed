"""kLed BLE bridge: HTTP -> BLE panel (runs on the host, not in Docker).

The Docker Desktop VM on macOS has no CoreBluetooth, so the web container talks
to this small process over HTTP on 127.0.0.1:8765.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import time
from typing import Optional

import uvicorn
from dataclasses import dataclass
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from pathlib import Path
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel, Field

from pixeljoy import protocol as P
from pixeljoy.client import PixelJoy, PixelJoyError, find, scan
from pixeljoy.render import render_glyphs

import sys

_BRIDGE_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _BRIDGE_DIR.parent
for _p in (str(_BRIDGE_DIR), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import textfx  # noqa: E402
from gateway import GatewayError, GatewayHttpClient, gateway_host, normalize_gateway_url  # noqa: E402
from app import fonts as kfonts  # noqa: E402

_FONTS_DIR = kfonts.FONTS_DIR
FONT_CANDIDATES = kfonts.FONT_CANDIDATES
DEFAULT_FONT = os.environ.get("PIXELJOY_FONT", kfonts.DEFAULT_FONT)


def _font_key(name: Optional[str]) -> str:
    return kfonts.normalize_font(name or DEFAULT_FONT)


def resolve_font(name: Optional[str]) -> Optional[str]:
    """Resolve any legacy font name/path to the single fixed TerminusPixel16-Bold face."""
    return kfonts.resolve_font(name or DEFAULT_FONT)


def _resolve_strike(font_path: Optional[str], size: int, panel_h: int = 16) -> tuple[Optional[str], int, bool]:
    return kfonts.resolve_strike(font_path or DEFAULT_FONT, size, panel_h=panel_h)


def text_glyphs(text: str, size: int, font_path: Optional[str], panel_h: int):
    """Rasterise text into panel-high 1-bpp glyphs via the shared unified font engine."""
    rows_list = kfonts.rasterize_glyph_rows(text, size=size, font_path=font_path or DEFAULT_FONT, panel_h=panel_h)
    return [P.Glyph(rows) for rows in rows_list]


def available_fonts() -> list[dict]:
    return kfonts.available_fonts()

logging.basicConfig(level=os.environ.get("BRIDGE_LOG", "INFO"))
log = logging.getLogger("kled-bridge")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

app = FastAPI(title="kLed BLE bridge", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def parse_color(value: str) -> tuple[int, int, int]:
    s = (value or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", s):
        raise HTTPException(400, f"bad colour {value!r}; use rrggbb or #rrggbb")
    return tuple(int(s[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _install_reliable_upload(pj: PixelJoy) -> None:
    """Replace PixelJoy.upload with paced BLE streaming + A4 lost-packet retransmit."""
    async def reliable_upload(name: str, data: bytes) -> None:
        multi, packets = P.send_file_frames(name, data, pj.mtu)
        log.info("upload %s: %d bytes in %d frame(s)", name, len(data), len(packets))
        if not multi:
            await pj._write(packets[0])
            r = await pj._expect(cmd=P.Cmd.SEND_FILE, timeout=15.0)
            if not r.payload or r.payload[0] != 1:
                await pj._write(P.delete_file(name))
                raise PixelJoyError(f"upload failed: {r.payload.hex(' ')}")
            return

        no_wait = bool(pj.properties and pj.properties.support_no_response_a4)
        if not no_wait:
            await pj.send_multi(packets, expect_file_reply=True)
            r = await pj._expect(cmd=P.Cmd.SEND_FILE, timeout=15.0)
            if not r.payload or r.payload[0] != 1:
                await pj._write(P.delete_file(name))
                raise PixelJoyError(f"upload failed: {r.payload.hex(' ')}")
            return

        burst = 4  # ~2 KB per 35 ms (~58 KB/s), safely within BLE 1M & SPI-flash erase rate
        i = 0
        final_reply = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 25.0
        while final_reply is None:
            while i < len(packets):
                end = min(i + burst, len(packets))
                for j in range(i, end):
                    await pj._write(packets[j])
                i = end
                await asyncio.sleep(0.035)
                while not pj._rx.empty():
                    r = pj._rx.get_nowait()
                    if r.head == P.HEAD_MULTI_ACK_V2:
                        ack = P.parse_multi_ack(r)
                        if ack.resend_from:
                            log.warning("A4 mid-stream resend from packet %d/%d", ack.resend_from, len(packets))
                            i = max(0, ack.resend_from - 1)
                    elif r.head == P.HEAD_DEV and r.cmd == P.Cmd.SEND_FILE:
                        final_reply = r
                        break
                if final_reply is not None:
                    break
            if final_reply is not None:
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise PixelJoyError(f"upload timeout for {name} ({len(data)} B, {len(packets)} pkts)")
            try:
                r = await pj._expect(heads=(P.HEAD_DEV, P.HEAD_MULTI_ACK_V2), timeout=min(8.0, remaining))
            except asyncio.TimeoutError as exc:
                raise PixelJoyError(f"upload timeout for {name} ({len(data)} B, {len(packets)} pkts)") from exc
            if r.head == P.HEAD_DEV and r.cmd == P.Cmd.SEND_FILE:
                final_reply = r
            elif r.head == P.HEAD_MULTI_ACK_V2:
                ack = P.parse_multi_ack(r)
                if ack.resend_from:
                    log.warning("A4 tail resend from packet %d/%d", ack.resend_from, len(packets))
                    i = max(0, ack.resend_from - 1)

        if not final_reply.payload or final_reply.payload[0] != 1:
            await pj._write(P.delete_file(name))
            raise PixelJoyError(f"upload failed: {final_reply.payload.hex(' ')}")

    pj.upload = reliable_upload


class TransientPanelError(RuntimeError):
    """Temporary panel-side failure (e.g. a slow GIF upload); do not drop the BLE link."""


@dataclass
class FoundInfo:
    """Panel identity when connected through the ESP32 gateway (no bleak BLEDevice)."""
    name: str
    address: str
    model: P.Model


class Panel:
    """One BLE connection, serialized: the panel accepts a single connection and one command at a time."""

    def __init__(self) -> None:
        self.pj = None
        self.found = None
        self.firmware: Optional[str] = None
        self.lock = asyncio.Lock()
        self.transport = "local"

    @property
    def connected(self) -> bool:
        return self.pj is not None

    def info(self) -> dict:
        if not self.pj or not self.found:
            return {"connected": False}
        m = self.found.model
        props = None
        pr = getattr(self.pj, "properties", None)
        if pr is not None:
            props = {
                "support_lock": bool(pr.support_lock),
                "locked": bool(pr.locked),
                "support_pack_v2": bool(pr.support_pack_v2),
                "support_600_txt": bool(pr.support_600_txt),
                "support_text_bg_color": bool(pr.support_text_bg_color),
                "support_text_align": bool(pr.support_text_align),
                "vertical_flip": bool(pr.vertical_flip),
            }
        addr = self.found.device.address if hasattr(self.found, "device") else self.found.address
        return {
            "connected": True,
            "name": self.found.name,
            "address": addr,
            "model": {"pid": m.pid, "width": m.width, "height": m.height, "chip": m.chip},
            "firmware": self.firmware,
            "properties": props,
            "transport": self.transport,
        }

    async def _open_local(self, name: Optional[str], address: Optional[str], timeout: float) -> None:
        # Gateway mode stores a real BLE MAC (a4:..); CoreBluetooth uses UUIDs, so a MAC
        # cannot be matched locally — find the panel by its advertised name instead.
        if address and ":" in address:
            address = None
        f = await find(timeout=timeout, address=address, name=name)
        pj = PixelJoy(f.device, f.model)
        await pj.connect()
        _install_reliable_upload(pj)
        _reset_slot_state()
        self.pj, self.found = pj, f
        self.transport = "local"
        try:
            self.firmware = await pj.firmware_version()
        except Exception:  # noqa: BLE001
            self.firmware = None
        log.info("connected (local BLE): %s (%s)", f.name, f.device.address)

    async def _open_gateway(self, name: Optional[str], address: Optional[str], timeout: float) -> None:
        url = gateway_url()
        if not url:
            raise PixelJoyError("IP шлюза не указан (Настройки → Шлюз BLE)")
        if gateway_client.base_url != url:
            gateway_client.set_url(url)
        st = await gateway_client.status(timeout=6.0)
        if not st.get("online"):
            raise PixelJoyError(f"ESP32-шлюз {gateway_host(url)} не в сети")
        conn = gateway_client
        models = P.load_models()
        want_name = (name or "").lower()
        want_addr = (address or "").lower()
        is_mac = ":" in want_addr and len(want_addr) == 17
        if is_mac:
            # Auto-reconnect to the known panel: connect directly by its BLE MAC (no scan).
            chosen_addr = want_addr
            chosen_name = name or "P0AE"
            model = _model_by_name(chosen_name)
            if model is None:
                raise PixelJoyError(f"неизвестная модель панели {chosen_name!r}")
        else:
            scan_s = max(2.0, min(float(timeout or 4.0), 4.0))
            res = await conn.call("scan", timeout=scan_s + 10.0, timeout_ms=int(scan_s * 1000))
            cands: list[tuple[int, dict, P.Model]] = []
            for d in res.get("devices") or []:
                adv_name = (d.get("name") or "").strip()
                if not adv_name:
                    continue
                if want_name and want_name not in adv_name.lower():
                    continue
                m = _model_from_adv(adv_name, d.get("uuids") or [], models)
                if m is not None:
                    cands.append((int(d.get("rssi") or -999), d, m))
            if not cands:
                raise PixelJoyError("панель PixelJoy не найдена рядом со шлюзом")
            rssi, chosen, model = max(cands, key=lambda c: c[0])
            chosen_addr = str(chosen.get("address") or "")
            chosen_name = str(chosen.get("name") or model.name)
            log.info("gateway scan picked %s (%s, %d dBm)", chosen_name, chosen_addr, rssi)
        cinfo = await conn.call("connect", timeout=25.0, address=chosen_addr, name=chosen_name, timeout_ms=8000,
                                service_uuid=model.service_uuid, write_uuid=model.write_uuid, notify_uuid=model.notify_uuid)
        mtu = int(cinfo.get("mtu") or 23)
        gw = GatewayPanelClient(conn, model, mtu)
        try:
            await gw.handshake()
            gw.properties = await gw.read_properties()
            gw.pack_v2_num = gw.properties.preferred_pack_v2_num
            if gw.properties.support_pack_v2 and gw.properties.pack_v2_num != gw.pack_v2_num:
                await gw._write(P.set_multi_pack_v2(True, gw.pack_v2_num))
            await conn.call("epoch", timeout=5.0, ms=int(time.time() * 1000))
            await gw.sync_time(None)
        except Exception:
            try:
                await conn.call("disconnect", timeout=6.0)
            except Exception:  # noqa: BLE001
                pass
            raise
        self.pj = gw
        self.found = FoundInfo(name=chosen_name, address=chosen_addr, model=model)
        self.transport = "gateway"
        _reset_slot_state()
        try:
            self.firmware = await gw.firmware_version()
        except Exception:  # noqa: BLE001
            self.firmware = None
        log.info("connected (ESP32 gateway): %s (%s) mtu=%d", chosen_name, chosen_addr, gw.mtu)

    async def _open(self, name: Optional[str], address: Optional[str], timeout: float) -> None:
        if panel_transport() == "gateway":
            await self._open_gateway(name, address, timeout)
        else:
            await self._open_local(name, address, timeout)

    async def _close(self) -> None:
        if self.pj is not None:
            if isinstance(self.pj, GatewayPanelClient):
                try:
                    await self.pj.conn.call("disconnect", timeout=6.0)
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    await asyncio.wait_for(self.pj.__aexit__(None, None, None), 5)
                except Exception:  # noqa: BLE001
                    pass
        self.pj = None
        self.firmware = None
        _reset_slot_state()
        log.info("disconnected")

    async def run(self, factory):
        """Run factory(pj) under the lock; map panel errors to HTTP errors."""
        async with self.lock:
            if not self.pj:
                raise HTTPException(409, "panel not connected; POST /connect first")
            try:
                return await factory(self.pj)
            except TransientPanelError as e:
                log.warning("panel busy: %r", e)
                raise HTTPException(504, str(e))
            except PixelJoyError as e:
                log.warning("panel error: %r", e)
                await self._close()
                raise HTTPException(502, str(e))
            except GatewayError as e:
                log.warning("gateway error: %r (kind=%s)", e, e.kind)
                if e.kind in ("ble", "ble-disconnected", "device", "gateway-timeout", "offline", "gateway"):
                    await self._close()
                raise HTTPException(502, str(e))
            except (asyncio.TimeoutError, OSError) as e:
                log.exception("ble error")
                await self._close()
                raise HTTPException(502, f"ble error: {e!r}")


panel = Panel()

# 8-slot SHA-256 LRU panel flash cache (`dyn000001..dyn000008` + `img000001..img000008`).
# AC6951C ignores SHOW_IMG when the name equals the currently displayed image, and it
# only (re)loads a GIF when SHOW_GIF causes a real mode transition (IMG -> GIF).
# By keeping up to 8 dynamic GIF slots (~160 KB total in external SPI flash) and 8 prime
# PNG slots indexed by SHA-256:
#   - repeating the currently playing GIF is an instant no-op (0 BLE bytes);
#   - switching back to any already-uploaded GIF skips CMD_SEND_FILE completely (0 B flash
#     write!) and performs a ~40-80 ms SHOW_IMG(prime_slot) -> SHOW_GIF(dyn_slot) switch.
_IMG_SLOTS = tuple(f"img{i:06d}" for i in range(1, 9))
_GIF_SLOTS = tuple(f"dyn{i:06d}" for i in range(1, 9))
_img_slot_seq = 0
_gif_slot_seq = 0
_active_img_name = ""
_active_gif_name = ""
_active_img_sha = ""
_active_gif_sha = ""
_active_gif_speed = -1
_img_staged_at: dict[str, float] = {}
_gif_staged_at: dict[str, float] = {}
_gif_prime: dict[str, str] = {}
_img_slot_sha: dict[str, str] = {}
_gif_slot_sha: dict[str, str] = {}
_img_slot_lru: dict[str, int] = {}
_gif_slot_lru: dict[str, int] = {}
_slot_lru_seq = 0
_slots_need_verify: set[str] = set()
_SLOT_RESERVATION_TTL_S = 180.0


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _touch_slot_lru(name: str, is_gif: bool = True) -> None:
    global _slot_lru_seq
    _slot_lru_seq += 1
    if is_gif:
        _gif_slot_lru[name] = _slot_lru_seq
        pr = _gif_prime.get(name)
        if pr:
            _img_slot_lru[pr] = _slot_lru_seq
    else:
        _img_slot_lru[name] = _slot_lru_seq


def _record_img_slot(name: str, sha: str) -> None:
    if name in _IMG_SLOTS and sha:
        _img_slot_sha[name] = sha
        _slots_need_verify.discard(name)
        _touch_slot_lru(name, is_gif=False)


def _record_gif_slot(name: str, sha: str, prime_name: str = "") -> None:
    if name in _GIF_SLOTS and sha:
        _gif_slot_sha[name] = sha
        _slots_need_verify.discard(name)
        if prime_name:
            _gif_prime[name] = prime_name
        _touch_slot_lru(name, is_gif=True)


def _evict_slot(name: str) -> None:
    _gif_slot_sha.pop(name, None)
    _gif_slot_lru.pop(name, None)
    _img_slot_sha.pop(name, None)
    _img_slot_lru.pop(name, None)
    _slots_need_verify.discard(name)


def _find_cached_gif_slot(sha: str, exclude: tuple[str, ...] | set[str] = ()) -> Optional[str]:
    if not sha:
        return None
    _prune_staged_slots()
    excl = set(exclude) | set(_gif_staged_at.keys())
    best: Optional[str] = None
    best_lru = -1
    for slot, s_sha in _gif_slot_sha.items():
        if s_sha == sha and slot not in excl:
            lru = _gif_slot_lru.get(slot, 0)
            if lru > best_lru:
                best = slot
                best_lru = lru
    return best


def _find_cached_img_slot(sha: str, exclude: tuple[str, ...] | set[str] = ()) -> Optional[str]:
    if not sha:
        return None
    _prune_staged_slots()
    excl = set(exclude) | set(_img_staged_at.keys())
    best: Optional[str] = None
    best_lru = -1
    for slot, s_sha in _img_slot_sha.items():
        if s_sha == sha and slot not in excl:
            lru = _img_slot_lru.get(slot, 0)
            if lru > best_lru:
                best = slot
                best_lru = lru
    return best


def _reset_slot_state() -> None:
    """Reset active/staged/cached slot bookkeeping (on disconnect, reconnect, or in tests)."""
    global _img_slot_seq, _gif_slot_seq, _active_img_name, _active_gif_name
    global _active_img_sha, _active_gif_sha, _active_gif_speed, _slot_lru_seq
    _img_slot_seq = 0
    _gif_slot_seq = 0
    _active_img_name = ""
    _active_gif_name = ""
    _active_img_sha = ""
    _active_gif_sha = ""
    _active_gif_speed = -1
    _slot_lru_seq = 0
    _img_staged_at.clear()
    _gif_staged_at.clear()
    _gif_prime.clear()
    _img_slot_sha.clear()
    _gif_slot_sha.clear()
    _img_slot_lru.clear()
    _gif_slot_lru.clear()
    _slots_need_verify.clear()


def _prune_staged_slots() -> None:
    now = time.time()
    for table in (_img_staged_at, _gif_staged_at):
        for name, ts in list(table.items()):
            if now - ts > _SLOT_RESERVATION_TTL_S:
                table.pop(name, None)


def _next_img_slot(exclude: tuple[str, ...] | set[str] = ()) -> str:
    global _img_slot_seq
    _prune_staged_slots()
    n = len(_IMG_SLOTS)
    active = {_active_img_name} if _active_img_name else set()
    pending = {name for name, _ts in
               sorted(_img_staged_at.items(), key=lambda kv: kv[1])[-2:]}
    bound_primes = {
        pr for gslot, pr in _gif_prime.items()
        if pr and gslot in _gif_slot_sha
    }
    blocked = active | pending | set(exclude)
    # 1) Prefer empty (uncached) slots not currently bound as a cached GIF prime.
    for _ in range(n):
        cand = _IMG_SLOTS[_img_slot_seq % n]
        _img_slot_seq += 1
        if cand not in blocked and cand not in _img_slot_sha and cand not in bound_primes:
            return cand
    # 2) Any empty (uncached) unblocked slot.
    for _ in range(n):
        cand = _IMG_SLOTS[_img_slot_seq % n]
        _img_slot_seq += 1
        if cand not in blocked and cand not in _img_slot_sha:
            return cand
    # 3) LRU among unblocked slots not bound to an active cached GIF prime.
    unbound_cands = [s for s in _IMG_SLOTS if s not in blocked and s not in bound_primes]
    if unbound_cands:
        return min(unbound_cands, key=lambda s: _img_slot_lru.get(s, 0))
    # 4) LRU among all unblocked slots.
    cands = [s for s in _IMG_SLOTS if s not in blocked]
    if cands:
        return min(cands, key=lambda s: _img_slot_lru.get(s, 0))
    fallback = [s for s in _IMG_SLOTS if s not in (active | set(exclude))]
    if fallback:
        return min(fallback, key=lambda s: _img_slot_lru.get(s, 0))
    name = _IMG_SLOTS[_img_slot_seq % n]
    _img_slot_seq += 1
    return name


def _next_gif_slot(exclude: tuple[str, ...] | set[str] = ()) -> str:
    global _gif_slot_seq
    _prune_staged_slots()
    n = len(_GIF_SLOTS)
    active = {_active_gif_name} if _active_gif_name else set()
    pending = {name for name, _ts in
               sorted(_gif_staged_at.items(), key=lambda kv: kv[1])[-2:]}
    blocked = active | pending | set(exclude)
    # 1) Fill empty (uncached) slots sequentially dyn000001..dyn000008 first.
    for _ in range(n):
        cand = _GIF_SLOTS[_gif_slot_seq % n]
        _gif_slot_seq += 1
        if cand not in blocked and cand not in _gif_slot_sha:
            return cand
    # 2) Once all slots hold cached media, evict the least-recently-used unblocked slot.
    cands = [s for s in _GIF_SLOTS if s not in blocked]
    if cands:
        return min(cands, key=lambda s: _gif_slot_lru.get(s, 0))
    fallback = [s for s in _GIF_SLOTS if s not in (active | set(exclude))]
    if fallback:
        return min(fallback, key=lambda s: _gif_slot_lru.get(s, 0))
    name = _GIF_SLOTS[_gif_slot_seq % n]
    _gif_slot_seq += 1
    return name


async def _verify_panel_file_exists(pj, name: str) -> bool:
    """Ask AC6951C whether `name` still exists in SPI flash (ASK_FILE_EXIST 0x09)."""
    write_fn = getattr(pj, "_write", None)
    expect_fn = getattr(pj, "_expect", None)
    if not callable(write_fn) or not callable(expect_fn):
        return True
    try:
        await write_fn(P.ask_file_exist(name))
        reply = await expect_fn(cmd=P.Cmd.ASK_FILE_EXIST, timeout=1.0)
        pl = getattr(reply, "payload", b"")
        return bool(pl and pl[0] == 1)
    except Exception:  # noqa: BLE001
        return False

_LEGACY_BRIDGE_STATE_FILE = Path(__file__).resolve().parent / "bridge_state.json"
_DATA_DIR_ENV = (os.environ.get("DATA_DIR") or "").strip()
BRIDGE_STATE_FILE = (
    Path(_DATA_DIR_ENV) / "bridge_state.json"
    if _DATA_DIR_ENV
    else _LEGACY_BRIDGE_STATE_FILE
)


def _load_bridge_state() -> dict:
    for cand in (BRIDGE_STATE_FILE, _LEGACY_BRIDGE_STATE_FILE):
        try:
            if cand.is_file():
                st = json.loads(cand.read_text(encoding="utf-8"))
                return st if isinstance(st, dict) else {}
        except Exception:  # noqa: BLE001
            continue
    return {}


def _save_bridge_state(st: dict) -> None:
    try:
        BRIDGE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        BRIDGE_STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


gateway_client = GatewayHttpClient()
_gateway_upload_backoff_until = 0.0
_cached_alarm_sync: Optional[dict] = None
_cached_sleep_sync: Optional[dict] = None


def panel_transport() -> str:
    env = (os.environ.get("BLE_TRANSPORT") or "").strip().lower()
    if env in ("local", "gateway"):
        return env
    t = str(_load_bridge_state().get("transport") or "local").lower()
    return "gateway" if t == "gateway" else "local"


def gateway_url() -> str:
    return normalize_gateway_url(_load_bridge_state().get("gateway_url") or "")


def _model_from_adv(adv_name: str, uuids, models) -> Optional[P.Model]:
    parsed = []
    for u in uuids or []:
        raw = str(u).lower().replace("-", "")
        if raw.startswith("0x"):
            raw = raw[2:]
        if len(raw) == 4:
            parsed.append(P.uuid16(raw))
        elif len(raw) == 32:
            parsed.append(f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}")
    m = P.match_model(adv_name, parsed, models)
    if m is None:
        for mm in models:
            if adv_name == mm.name or mm.pid in adv_name:
                m = mm
                break
    return m


def _model_by_name(name: str) -> Optional[P.Model]:
    if not name:
        return None
    for m in P.load_models():
        if name.lower() == m.name.lower() or m.pid in name:
            return m
    return None


def _parse_fw_tuple(fw: Any) -> tuple[int, int, int]:
    s = str(fw or "").strip().lstrip("vV")
    parts = re.findall(r"\d+", s)
    if len(parts) >= 3:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    if len(parts) == 2:
        return (int(parts[0]), int(parts[1]), 0)
    return (0, 0, 0)


class GatewayPanelClient:
    """PixelJoy-compatible client whose BLE operations run on the ESP32 gateway.

    Framing, handshake, time sync and everything else stays here; the firmware
    executes GATT writes, notifications, paced A2 uploads and (on v2.9.0+) single-request
    binary `/panel/show_media` plus L1/L2 SHA-256 cached slot switches.
    """

    def __init__(self, conn: GatewayHttpClient, model: P.Model, mtu: int) -> None:
        self.conn = conn
        self.model = model
        self.mtu = max(23, min(int(mtu or 23), 512))
        self.properties = None
        self.pack_v2_num = 1
        self._gif_i = 0
        self._img_i = 0
        self._fast_media_disabled = False
        self._psram_known_shas: set[str] = set()
        self._last_gw_uptime = int((conn.info or {}).get("uptime") or 0)

    def supports_fast_media(self) -> bool:
        if self._fast_media_disabled:
            return False
        info = self.conn.info or {}
        up = int(info.get("uptime") or 0)
        if up and self._last_gw_uptime and up < self._last_gw_uptime:
            # Gateway rebooted -> its PSRAM L2 cache is empty.
            self._psram_known_shas.clear()
        if up:
            self._last_gw_uptime = up
        if info.get("fast_media") is True:
            return True
        if info.get("fast_media") is False:
            return False
        return _parse_fw_tuple(info.get("fw")) >= (2, 9, 0)

    async def _call(self, op: str, timeout: float, **params):
        try:
            return await self.conn.call(op, timeout=timeout, **params)
        except GatewayError as e:
            if e.kind == "timeout":
                raise PixelJoyError(str(e)) from e
            raise

    async def _write(self, data: bytes) -> None:
        await self._call("write", timeout=25.0, data=base64.b64encode(data).decode("ascii"))

    async def _expect(self, *, cmd: Optional[int] = None, heads: tuple[int, ...] = (P.HEAD_DEV,), timeout: float = 5.0) -> P.Reply:
        res = await self._call("expect", timeout=timeout + 8.0, cmd=cmd, heads=list(heads), timeout_ms=int(timeout * 1000))
        raw = base64.b64decode(res.get("raw") or "")
        try:
            return P.parse_reply(raw)
        except P.FrameError as e:
            raise PixelJoyError(f"unparsed notification: {e}") from e

    async def drain(self, seconds: float) -> list[P.Reply]:
        res = await self._call("drain", timeout=seconds + 8.0, timeout_ms=int(seconds * 1000))
        out: list[P.Reply] = []
        for b in res.get("frames") or []:
            try:
                out.append(P.parse_reply(base64.b64decode(b)))
            except Exception:  # noqa: BLE001
                continue
        return out

    async def handshake(self, attempts: int = 3) -> None:
        r1 = None
        for _ in range(attempts):
            await self._write(P.handshake_first())
            try:
                r1 = await self._expect(cmd=P.Cmd.SHAKE_HAND_FIRST, timeout=1.0)
                break
            except PixelJoyError:
                continue
        if r1 is None:
            raise PixelJoyError("no reply to handshake 1")
        log.info("handshake 1 reply payload: %s", r1.payload.hex(" "))
        await self._write(P.handshake_second(r1.payload))
        r2 = await self._expect(cmd=P.Cmd.SHAKE_HAND_SECOND, timeout=3.0)
        log.info("handshake 2 reply payload: %s", r2.payload.hex(" "))
        if not P.handshake_second_ok(r2.payload):
            raise PixelJoyError(f"handshake rejected: {r2.payload.hex(' ')}")

    async def read_properties(self) -> P.Properties:
        await self._write(P.read_property())
        r = await self._expect(cmd=P.Cmd.READ_PROPERTY, timeout=5.0)
        return P.parse_properties(r.payload)

    async def firmware_version(self) -> str:
        await self._write(P.get_firmware_version())
        r = await self._expect(cmd=P.Cmd.GET_FIRMWARE_VERSION, timeout=5.0)
        return P.parse_version(r.payload)

    async def power(self, on: bool) -> None:
        await self._write(P.switch_light(on))

    async def show_clock(self, style: int = 0, h24: bool = True, date: bool = False,
                         color: tuple[int, int, int] = (255, 255, 255)) -> None:
        await self._write(P.show_clock(style, h24, date, color))

    async def brightness(self, level: int) -> None:
        await self._write(P.set_brightness(level))

    async def sync_time(self, tz_name: Optional[str] = None) -> None:
        await self._write(P.frame(P.Cmd.SET_TIME_ZONE, P.time_zone_payload(tz_name)))
        await self._write(P.sync_time())
        await self._write(P.start_sync_time())

    async def _send_cmd(self, cmd: int, payload: bytes) -> None:
        await self._call("send_cmd", timeout=25.0, cmd=cmd,
                         payload=base64.b64encode(payload).decode("ascii"), mtu=self.mtu,
                         pack_v2_num=self.pack_v2_num)

    async def upload(self, name: str, data: bytes, *,
                     after_cmd: Optional[int] = None,
                     after_payload: Optional[bytes] = None) -> bool:
        t0 = time.time()
        global _gateway_upload_backoff_until
        if time.time() < _gateway_upload_backoff_until:
            raise TransientPanelError("панель ещё занята предыдущей загрузкой")
        combined = False
        try:
            if len(data) <= 3500:
                # Small files (clock frames, icons) travel in one request; when after_cmd is
                # given, the firmware sends SHOW_IMG immediately in the same RPC call.
                extra: dict = {}
                if after_cmd is not None and after_payload is not None and len(after_payload) <= 240:
                    extra["after_cmd"] = int(after_cmd)
                    extra["after_payload"] = base64.b64encode(after_payload).decode("ascii")
                    combined = True
                res = await self.conn._call_timed("upload_small", 15.0, name=name,
                                                  data=base64.b64encode(data).decode("ascii"),
                                                  mtu=self.mtu, pack_v2_num=self.pack_v2_num,
                                                  **extra)
                t1 = time.time()
            else:
                log.info("gateway upload %s: %d bytes", name, len(data))
                # Chunk large files so every HTTP request stays small for the board's heap.
                await self.conn._call_timed("upload_begin", 10.0, name=name, total=len(data), mtu=self.mtu,
                                            pack_v2_num=self.pack_v2_num)
                step = 4096
                for off in range(0, len(data), step):
                    part = data[off:off + step]
                    await self.conn._call_timed("upload_chunk", 10.0, data=base64.b64encode(part).decode("ascii"))
                t1 = time.time()
                res = await self.conn._call_timed("upload_end", 18.0)
                log.info("gateway upload %s done: %.2fs", name, time.time() - t0)
        except GatewayError as e:
            if e.kind == "timeout":
                _gateway_upload_backoff_until = time.time() + 3.0
                log.warning("gateway upload %s: slow panel (%s)", name, e)
                raise TransientPanelError("панель не успела принять файл (таймаут загрузки)") from e
            raise
        payload = base64.b64decode(res.get("payload") or "")
        if not payload or payload[0] != 1:
            _gateway_upload_backoff_until = time.time() + 3.0
            try:
                await self._write(P.delete_file(name))
            except Exception:  # noqa: BLE001
                pass
            raise PixelJoyError(f"upload failed: {payload.hex(' ')}")
        if combined and res.get("shown_ack") is False:
            log.warning("gateway upload %s: SHOW_IMG was not acked by panel", name)
        return combined

    # Reuse fixed rotating slot names instead of a fresh random name every upload: a new
    # random file each second fills the panel's flash directory and its writes degrade to
    # ~7 s each. Never reuse the *currently displayed* image filename: AC6951C ignores
    # SHOW_IMG(name) when `name` equals the active image and only reloads it on its
    # 3-second loop timer. Four rotating app-style slots force an immediate swap and leave
    # room for one preloaded (staged) file while the current GIF/PNG is still playing.
    _GIF_NAMES = _GIF_SLOTS
    _IMG_NAMES = _IMG_SLOTS

    async def show_cached_gif(self, name: str, speed: int = 600,
                              prime_name: Optional[str] = None) -> None:
        """Switch to an already-uploaded panel flash slot (0 B CMD_SEND_FILE).
        Uses atomic 1-RPC `show_cached` on v2.9.0+ gateways, falling back to legacy `/rpc`."""
        if self.supports_fast_media():
            try:
                await self._call(
                    "show_cached",
                    10.0,
                    name=name,
                    prime_name=prime_name or "",
                    speed=int(speed),
                    mtu=self.mtu,
                )
                return
            except GatewayError as e:
                msg = str(e).lower()
                if e.kind == "unsupported" or "unknown op" in msg:
                    self._fast_media_disabled = True
                else:
                    raise
        if prime_name:
            await self._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(prime_name))
            await asyncio.sleep(0.02)
        await self._send_cmd(P.Cmd.SHOW_GIF, P.show_gif_payload(name, speed))

    async def show_media_fast(
        self,
        name: str,
        gif_data: bytes,
        gif_sha: str,
        speed: int = 600,
        prime_name: str = "",
        prime_data: bytes = b"",
        prime_sha: str = "",
    ) -> Optional[dict]:
        """v2.9.0+ fast path: try 0-Wi-Fi `show_by_hash` from gateway PSRAM L2 cache first,
        then single-TCP binary `POST /panel/show_media` (0 Base64, atomic prime->upload->SHOW_GIF).
        Returns None if the gateway runs older firmware (< 2.9.0) so caller falls back cleanly."""
        global _gateway_upload_backoff_until
        if not self.supports_fast_media():
            return None
        if time.time() < _gateway_upload_backoff_until:
            raise TransientPanelError("панель ещё занята предыдущей загрузкой")
        need_prime_upload = bool(prime_name and prime_data)
        if gif_sha and gif_sha in self._psram_known_shas and (
            not need_prime_upload or (prime_sha and prime_sha in self._psram_known_shas)
        ):
            try:
                res = await self._call(
                    "show_by_hash",
                    18.0,
                    name=name,
                    sha256=gif_sha,
                    speed=int(speed),
                    mtu=self.mtu,
                    prime_name=prime_name or "",
                    prime_sha256=prime_sha if need_prime_upload else "",
                )
                return {"primed": bool(prime_name), "l2_hit": True, **(res or {})}
            except GatewayError as e:
                msg = str(e).lower()
                if e.kind == "cache-miss" or "cache" in msg:
                    self._psram_known_shas.discard(gif_sha)
                    if prime_sha:
                        self._psram_known_shas.discard(prime_sha)
                elif e.kind == "unsupported" or "unknown op" in msg:
                    self._fast_media_disabled = True
                    return None
                elif e.kind == "timeout":
                    _gateway_upload_backoff_until = time.time() + 3.0
                    raise TransientPanelError("панель не успела принять файл (таймаут загрузки)") from e
                else:
                    raise

        body = (prime_data if need_prime_upload else b"") + gif_data
        p_len = len(prime_data) if need_prime_upload else 0
        params = {
            "name": name,
            "speed": int(speed),
            "mtu": self.mtu,
            "prime_name": prime_name or "",
            "prime_len": p_len,
        }
        hdrs = {
            "X-Media-Name": name,
            "X-Media-Speed": str(int(speed)),
            "X-Media-Mtu": str(int(self.mtu)),
            "X-Prime-Name": prime_name or "",
            "X-Prime-Len": str(p_len),
        }
        try:
            res = await self.conn.post_binary("/panel/show_media", body, params=params, headers=hdrs, timeout=20.0)
        except GatewayError as e:
            if e.kind == "unsupported":
                self._fast_media_disabled = True
                return None
            if e.kind == "timeout":
                _gateway_upload_backoff_until = time.time() + 3.0
                raise TransientPanelError("панель не успела принять файл (таймаут загрузки)") from e
            raise
        if gif_sha:
            self._psram_known_shas.add(gif_sha)
        if need_prime_upload and prime_sha:
            self._psram_known_shas.add(prime_sha)
        return {"primed": bool(prime_name), "l2_hit": False, **(res or {})}

    async def show_png(self, png: bytes, name: Optional[str] = None) -> None:
        global _active_img_name, _active_gif_name
        if not name:
            name = _next_img_slot()
        show_pl = P.show_img_payload(name)
        sent = await self.upload(name, png, after_cmd=P.Cmd.SHOW_IMG, after_payload=show_pl)
        if not sent:
            await self._send_cmd(P.Cmd.SHOW_IMG, show_pl)
        _active_img_name = name
        _active_gif_name = ""
        _img_staged_at.pop(name, None)

    async def show_gif(self, gif: bytes, speed: int = 600, name: Optional[str] = None) -> None:
        global _active_img_name, _active_gif_name
        if not name:
            name = _next_gif_slot()
        await self.upload(name, gif)
        await self._send_cmd(P.Cmd.SHOW_GIF, P.show_gif_payload(name, speed))
        _active_gif_name = name
        _active_img_name = ""
        _gif_staged_at.pop(name, None)

    async def show_text(self, glyphs, style: P.TextStyle = P.TextStyle(), name: Optional[str] = None) -> None:
        props = self.properties
        s600 = bool(props and props.support_600_txt)
        name = "txt000001"
        await self.upload(name, P.text_file(glyphs, s600))
        if props and not props.support_text_bg_color:
            style.bg_color = None
        if props and not props.support_text_align:
            style.align = None
        await self._send_cmd(P.Cmd.SHOW_TEXT, P.show_text_payload(name, len(glyphs), style, s600))


async def _auto_reconnect_loop() -> None:
    """Reconnect to the last panel automatically after a BLE drop or power cycle.

    Manual /disconnect disables auto-reconnect (the panel is freed for the phone app);
    the next successful /connect enables it again.
    """
    last_wait_log = 0.0
    while True:
        await asyncio.sleep(2.0)
        st = _load_bridge_state()
        if panel.connected and isinstance(panel.pj, GatewayPanelClient):
            cur = gateway_url()
            if panel.pj.conn is not gateway_client or (cur and panel.pj.conn.base_url != cur):
                async with panel.lock:
                    if panel.connected and isinstance(panel.pj, GatewayPanelClient):
                        log.warning("gateway changed; dropping stale panel link")
                        panel.pj = None
                        panel.firmware = None
                        _reset_slot_state()
        if not st.get("auto") or not st.get("address") or panel.connected:
            continue
        try:
            async with panel.lock:
                st = _load_bridge_state()
                if panel.connected or not st.get("auto"):
                    continue
                await panel._open(st.get("name"), st.get("address"), 6.0)
                log.info("auto-reconnected to %s", st.get("name") or st.get("address"))
        except Exception as e:  # noqa: BLE001
            now = time.time()
            if now - last_wait_log > 30:
                log.warning("auto-connect waiting for panel %s: %s", st.get("address"), e)
                last_wait_log = now




async def _gateway_heartbeat_loop() -> None:
    """Keep the gateway 'adopted' while kLed uses it; refresh its status/IP/RSSI."""
    while True:
        await asyncio.sleep(3.0)
        url = gateway_url()
        if not url:
            continue
        if gateway_client.base_url != url:
            gateway_client.set_url(url)
        # Active BLE RPCs already refresh adoption on the ESP; only poll full status
        # when idle or every 15 s so 1 Hz clock updates don't compete with heartbeats.
        if gateway_client.fresh(2.5) and gateway_client.status_fresh(15.0):
            continue
        try:
            res = await gateway_client.call("heartbeat", timeout=6.0)
            aa = res.get("auto_alarm") if isinstance(res, dict) else None
            if isinstance(aa, dict) and not aa.get("synced") and _cached_alarm_sync:
                try:
                    await gateway_client.call("sync_alarms", timeout=6.0, **_cached_alarm_sync)
                except Exception:  # noqa: BLE001
                    pass
            aslp = res.get("auto_sleep") if isinstance(res, dict) else None
            if isinstance(aslp, dict) and not aslp.get("synced") and _cached_sleep_sync:
                try:
                    await gateway_client.call("sync_sleep", timeout=6.0, **_cached_sleep_sync)
                except Exception:  # noqa: BLE001
                    pass
            pinfo = res.get("panel") if isinstance(res, dict) else None
            if (
                isinstance(pinfo, dict)
                and not pinfo.get("connected")
                and panel.connected
                and isinstance(panel.pj, GatewayPanelClient)
            ):
                async with panel.lock:
                    if panel.connected and isinstance(panel.pj, GatewayPanelClient):
                        log.warning("gateway reports BLE disconnected; dropping stale panel link")
                        panel.pj = None
                        panel.firmware = None
                        _reset_slot_state()
        except Exception:  # noqa: BLE001
            pass


class ConnectReq(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    timeout: float = 10.0


class PowerReq(BaseModel):
    on: bool = True


class BrightnessReq(BaseModel):
    level: int = Field(ge=1, le=100)


class FlipReq(BaseModel):
    flip: bool = False


class TextReq(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    color: str = "ffffff"
    speed: int = Field(default=25, ge=0, le=100)
    rainbow: Optional[int] = Field(default=None, ge=0, le=255)
    font_path: Optional[str] = None
    font_size: int = Field(default=16, ge=6, le=32)
    # font_mode in the firmware is a text animation selector: 1 = scroll left, 2 = scroll right.
    # None -> auto: scroll left when the text is wider than the panel, static otherwise.
    mode: Optional[int] = Field(default=None, ge=0, le=12)
    once: bool = False


class ClockReq(BaseModel):
    style: int = Field(default=0, ge=0, le=9)
    h24: bool = True
    date: bool = False
    color: str = "ffffff"


class TextFxReq(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    effect: str
    color: str = "ffffff"
    speed: int = Field(default=25, ge=0, le=100)
    rainbow: Optional[int | bool] = None
    font_path: Optional[str] = None
    font_size: int = Field(default=16, ge=6, le=32)
    once: bool = False


class TimeReq(BaseModel):
    tz_name: str


class RawReq(BaseModel):
    cmd: int = Field(ge=0, le=255)
    payload: str = ""
    wait: float = Field(default=1.0, ge=0, le=10)


class TextPreviewReq(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    color: str = "ffffff"
    rainbow: bool = False
    font_path: Optional[str] = None
    font_size: int = Field(default=16, ge=6, le=32)


def glyphs_png(glyphs, color: tuple[int, int, int], gap: int = 1, rainbow: bool = False) -> tuple[bytes, int]:
    """Render pixeljoy glyphs into a horizontal RGB strip (what the panel shows)."""
    if not glyphs:
        return b"", 0
    h = len(glyphs[0].rows)
    widths = [len(g.rows[0]) for g in glyphs]
    total = sum(widths) + gap * max(0, len(glyphs) - 1)
    img = Image.new("RGB", (max(1, total), h), (0, 0, 0))
    px = img.load()
    x0 = 0
    for g, w in zip(glyphs, widths):
        for y, row in enumerate(g.rows):
            for x, bit in enumerate(row):
                if bit:
                    px[x0 + x, y] = textfx.rainbow_color_at(x0 + x, total) if rainbow else color
        x0 += w + gap
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue(), total


@app.post("/text/preview")
async def text_preview(req: TextPreviewReq):
    h = panel.found.model.height if panel.found else 16
    color = parse_color(req.color)
    glyphs = text_glyphs(req.text, req.font_size, req.font_path, h)
    png, total = glyphs_png(glyphs, color, rainbow=req.rainbow)
    return Response(content=png, media_type="image/png",
                    headers={"X-Text-Width": str(total), "X-Font": os.path.basename(resolve_font(req.font_path) or "default")})


@app.get("/fonts")
async def fonts():
    return available_fonts()


@app.get("/health")
async def health():
    return {"ok": True, "connected": panel.connected}


@app.get("/scan")
async def do_scan(timeout: float = Query(8.0, ge=2, le=30), show_all: bool = Query(False, alias="all")):
    found = await scan(timeout=timeout, show_all=show_all)
    out = []
    for f in found:
        out.append(
            {
                "address": f.device.address,
                "name": f.name,
                "rssi": f.rssi,
                "uuids": [str(u) for u in f.service_uuids],
                "model": None
                if not f.model
                else {
                    "pid": f.model.pid,
                    "width": f.model.width,
                    "height": f.model.height,
                    "chip": f.model.chip,
                },
            }
        )
    out.sort(key=lambda d: d["rssi"] or -999, reverse=True)
    return out


_bridge_started = False


def ensure_started() -> None:
    global _bridge_started
    if _bridge_started:
        return
    _bridge_started = True
    gateway_client.set_url(gateway_url())
    asyncio.create_task(_auto_reconnect_loop())
    asyncio.create_task(_gateway_heartbeat_loop())


@app.on_event("startup")
async def _bridge_startup() -> None:
    ensure_started()


@app.post("/connect")
async def connect(req: ConnectReq):
    async with panel.lock:
        if panel.connected:
            await panel._close()
        try:
            await panel._open(req.name, req.address, req.timeout)
        except PixelJoyError as e:
            raise HTTPException(404, str(e))
        except (asyncio.TimeoutError, OSError) as e:
            raise HTTPException(502, f"ble error: {e}")
        if panel.found is not None:
            st = _load_bridge_state()
            addr = panel.found.device.address if hasattr(panel.found, "device") else panel.found.address
            st.update({"auto": True, "address": addr, "name": panel.found.name})
            _save_bridge_state(st)
    return panel.info()


@app.post("/disconnect")
async def disconnect():
    st = _load_bridge_state()
    st["auto"] = False
    _save_bridge_state(st)
    async with panel.lock:
        await panel._close()
    return {"connected": False}


@app.get("/status")
async def status():
    return panel.info()


@app.post("/power")
async def power(req: PowerReq):
    await panel.run(lambda pj: pj.power(req.on))
    return {"ok": True, "on": req.on}


@app.post("/time")
async def set_time_zone(req: TimeReq):
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(req.tz_name)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"unknown timezone {req.tz_name!r}: {e}")
    await panel.run(lambda pj: pj.sync_time(req.tz_name))
    return {"ok": True, "tz": req.tz_name}


@app.post("/brightness")
async def brightness(req: BrightnessReq):
    await panel.run(lambda pj: pj.brightness(req.level))
    return {"ok": True, "level": req.level}


@app.post("/flip")
async def set_flip(req: FlipReq):
    """Panel orientation flip (SET_FLIP 0x15, persisted by the panel in its /set storage)."""
    async def work(pj: PixelJoy):
        await pj._write(P.set_flip(1 if req.flip else 0))
        state = bool(req.flip)
        try:
            pr = await pj.read_properties()
            pj.properties = pr
            state = bool(pr.vertical_flip)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "flip": state}
    return await panel.run(work)


@app.post("/text")
async def text(req: TextReq):
    if not req.text.strip():
        raise HTTPException(400, "empty text")
    if req.rainbow is None:
        color = parse_color(req.color)
    else:
        color = parse_color(req.color)

    async def work(pj: PixelJoy):
        glyphs = text_glyphs(req.text, req.font_size, req.font_path, pj.model.height)
        total = sum(g.width for g in glyphs) + max(0, len(glyphs) - 1)
        mode = req.mode if req.mode is not None else (1 if total > pj.model.width else 0)
        effect = "scroll_left" if mode == 1 else ("scroll_right" if mode == 2 else "static")
        # Native hardware text mode is perfectly smooth at any reading speed and has no
        # GIF slot limit. Use it for static text and normal scrolling text.
        # Custom palette rainbow, speed 0 (static frame) and "once" (must end dark)
        # still go through the GIF pipeline.
        use_fx = mode in (1, 2) or req.speed == 0 or bool(req.rainbow)
        if use_fx:
            payload, mkind, interval, n_frames, final_png = textfx.fx_media(
                effect,
                glyphs,
                pj.model.width,
                pj.model.height,
                color,
                req.speed,
                rainbow=bool(req.rainbow),
                once=req.once,
            )
            if mkind == "png":
                await _show_png_reliable(pj, payload)
            else:
                await _show_gif_reliable(pj, payload, textfx.DEFAULT_GIF_SPEED)
            return total, mode, mkind, interval, n_frames, final_png
        # Only static short text uses native hardware text mode (perfectly still).
        style = P.TextStyle(color=color, rainbow=None, speed=0, font_mode=0)
        await pj.show_text(glyphs, style)
        return total, mode, "native", 0, 1, b""

    total, mode, kind, interval, n_frames, final_png = await panel.run(work)
    out = {
        "ok": True,
        "text": req.text,
        "width": total,
        "mode": mode,
        "render": kind,
        "interval": interval,
        "frames": n_frames,
    }
    if req.once and kind == "gif" and final_png:
        out["cycle_s"] = round(n_frames * interval / 1000.0, 2)
        out["final_png_b64"] = base64.b64encode(final_png).decode("ascii")
    return out


@app.post("/text/fx")
async def text_fx(req: TextFxReq):
    if req.effect not in textfx.FX_IDS:
        raise HTTPException(404, f"unknown effect {req.effect!r}")
    color = parse_color(req.color)

    async def work(pj: PixelJoy):
        glyphs = text_glyphs(req.text, req.font_size, req.font_path, pj.model.height)
        payload, mkind, interval, n_frames, final_png = textfx.fx_media(
            req.effect,
            glyphs,
            pj.model.width,
            pj.model.height,
            color,
            req.speed,
            rainbow=bool(req.rainbow),
            once=req.once,
        )
        if mkind == "png":
            await _show_png_reliable(pj, payload)
        else:
            await _show_gif_reliable(pj, payload, textfx.DEFAULT_GIF_SPEED)
        return mkind, interval, n_frames, final_png

    mkind, interval, n_frames, final_png = await panel.run(work)
    out = {"ok": True, "effect": req.effect, "kind": mkind, "interval": interval, "frames": n_frames}
    if req.once and mkind == "gif" and final_png:
        out["cycle_s"] = round(n_frames * interval / 1000.0, 2)
        out["final_png_b64"] = base64.b64encode(final_png).decode("ascii")
    return out


@app.post("/text/fx/gif")
async def text_fx_gif(req: TextFxReq):
    """Raw GIF/PNG bytes exactly as sent to the panel (for preset cards)."""
    if req.effect not in textfx.FX_IDS:
        raise HTTPException(404, f"unknown effect {req.effect!r}")
    color = parse_color(req.color)
    w = panel.found.model.width if panel.found else 64
    h = panel.found.model.height if panel.found else 16
    glyphs = text_glyphs(req.text, req.font_size, req.font_path, h)
    payload, mkind, interval, n_frames, _final = textfx.fx_media(
        req.effect, glyphs, w, h, color, req.speed, rainbow=bool(req.rainbow), once=req.once
    )
    return Response(
        content=payload,
        media_type="image/gif" if mkind == "gif" else "image/png",
        headers={"X-Frames": str(n_frames), "X-Interval": str(interval), "X-Kind": mkind, "Cache-Control": "no-cache"},
    )


@app.post("/text/fx/preview")
async def text_fx_preview(req: TextFxReq):
    if req.effect not in textfx.FX_IDS:
        raise HTTPException(404, f"unknown effect {req.effect!r}")
    color = parse_color(req.color)
    w = panel.found.model.width if panel.found else 64
    h = panel.found.model.height if panel.found else 16
    glyphs = text_glyphs(req.text, req.font_size, req.font_path, h)
    png, n, interval = textfx.fx_sprite(
        req.effect, glyphs, w, h, color, req.speed, rainbow=bool(req.rainbow), once=req.once
    )
    return Response(
        content=png,
        media_type="image/png",
        headers={
            "X-Frames": str(n),
            "X-Interval": str(interval),
            "X-Effect": req.effect,
            "X-Width": str(w),
            "X-Height": str(h),
        },
    )


async def _send_cmd_acked(pj: PixelJoy, cmd: int, payload: bytes, timeout: float = 0.6):
    """Send a tiny command and wait for its A1 ack; None means the client has no _expect."""
    await pj._send_cmd(cmd, payload)
    expect = getattr(pj, "_expect", None)
    if expect is None:
        return None
    try:
        reply = await expect(cmd=cmd, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log.warning("panel command 0x%02X not acknowledged: %r", cmd, e)
        return False
    payload_bytes = getattr(reply, "payload", b"")
    if not payload_bytes:
        return False
    return payload_bytes[0] != 0


def _gif_first_frame_png(data: bytes, w: int, h: int) -> bytes:
    """Extract frame 0 of a panel GIF as a tiny RGB PNG for the image-mode prime."""
    im = Image.open(io.BytesIO(data))
    im.seek(0)
    fr = im.convert("RGB")
    if fr.size != (w, h):
        fr = ImageOps.fit(fr, (w, h), Image.LANCZOS)
    buf = io.BytesIO()
    fr.save(buf, "PNG")
    return buf.getvalue()


async def _show_png_reliable(pj: PixelJoy, png_bytes: bytes) -> dict:
    """Display a prepared 64x16 PNG using the 8-slot SHA-256 LRU panel flash cache."""
    global _active_img_name, _active_gif_name, _active_img_sha, _active_gif_sha, _active_gif_speed
    png_sha = _sha256_hex(png_bytes)
    if _active_img_name and _img_slot_sha.get(_active_img_name) == png_sha:
        _touch_slot_lru(_active_img_name, is_gif=False)
        return {"name": _active_img_name, "cached": True, "noop": True}

    has_low_level = callable(getattr(pj, "upload", None)) and callable(getattr(pj, "_send_cmd", None))
    cached_slot = _find_cached_img_slot(png_sha, exclude=(_active_img_name,))
    if cached_slot and cached_slot in _slots_need_verify:
        if not await _verify_panel_file_exists(pj, cached_slot):
            _evict_slot(cached_slot)
            cached_slot = None
        else:
            _slots_need_verify.discard(cached_slot)

    if cached_slot and has_low_level:
        await pj._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(cached_slot))
        _active_img_name = cached_slot
        _active_img_sha = png_sha
        _active_gif_name = ""
        _active_gif_sha = ""
        _active_gif_speed = -1
        _img_staged_at.pop(cached_slot, None)
        _touch_slot_lru(cached_slot, is_gif=False)
        return {"name": cached_slot, "cached": True, "noop": False}

    name = _next_img_slot()
    _evict_slot(name)
    show_png_fn = getattr(pj, "show_png", None)
    if show_png_fn is not None:
        await show_png_fn(png_bytes, name=name)
    else:
        await pj.upload(name, png_bytes)
        await pj._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(name))
    _record_img_slot(name, png_sha)
    _active_img_name = name
    _active_img_sha = png_sha
    _active_gif_name = ""
    _active_gif_sha = ""
    _active_gif_speed = -1
    _img_staged_at.pop(name, None)
    return {"name": name, "cached": False, "noop": False}


@app.post("/image")
async def image(file: UploadFile = File(...), fit: str = Form("stretch")):
    if fit not in {"stretch", "contain", "cover"}:
        raise HTTPException(400, "fit must be stretch, contain or cover")
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")

    async def work(pj: PixelJoy):
        w, h = pj.model.width, pj.model.height
        try:
            img = Image.open(io.BytesIO(data))
            if fit == "stretch" and img.format == "PNG" and img.mode == "RGB" and img.size == (w, h):
                return await _show_png_reliable(pj, data)
            img.load()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"cannot read image: {e}")
        img = img.convert("RGB")
        if fit == "stretch":
            out = img if img.size == (w, h) else img.resize((w, h), Image.LANCZOS)
        elif fit == "cover":
            out = ImageOps.fit(img, (w, h), Image.LANCZOS)
        else:
            out = Image.new("RGB", (w, h), (0, 0, 0))
            copy = img.copy()
            copy.thumbnail((w, h), Image.LANCZOS)
            out.paste(copy, ((w - copy.width) // 2, (h - copy.height) // 2))
        buf = io.BytesIO()
        out.save(buf, "PNG")
        return await _show_png_reliable(pj, buf.getvalue())

    res = await panel.run(work)
    return {"ok": True, "fit": fit, **(res or {})}


def _prepare_gif(data: bytes, w: int, h: int) -> bytes:
    gif = Image.open(io.BytesIO(data))
    n = getattr(gif, "n_frames", 1)
    frames = []
    for i in range(n):
        gif.seek(i)
        fr = gif.convert("RGB")
        if fr.size != (w, h):
            fr = ImageOps.fit(fr, (w, h), Image.LANCZOS)
        frames.append(fr)
    return textfx.encode_exact_gif(frames, textfx.HW_FRAME_MS, base_colors=32)


async def _show_gif_reliable(
    pj: PixelJoy,
    out: bytes,
    speed: int,
    prime_png_override: Optional[bytes] = None,
    force_prime: bool = False,
) -> dict:
    """Display a prepared GIF using the 8-slot SHA-256 LRU panel flash cache:
    - If `out` (by SHA-256) is already the active playing GIF at `speed`, returns immediately
      without re-uploading or re-sending SHOW_GIF (zero flicker, zero BLE bytes).
    - If `out` is already stored in one of `dyn000001..dyn000008`, skips `CMD_SEND_FILE`
      completely (0 B flash write) and switches via `SHOW_IMG(prime_slot) -> SHOW_GIF(slot)`.
    - Otherwise allocates an LRU slot, primes via SHOW_IMG when needed, uploads `out`, and
      records SHA-256 in the slot table (using single-request binary `/panel/show_media` on
      v2.9.0+ gateways with automatic fallback to `/rpc` on v2.6.3 / v2.8.2 and Local BLE)."""
    global _active_img_name, _active_gif_name, _active_img_sha, _active_gif_sha, _active_gif_speed
    w, h = pj.model.width, pj.model.height
    gif_sha = _sha256_hex(out)

    # 1) Already playing this exact GIF at this speed -> instant no-op.
    if (
        _active_gif_name
        and _gif_slot_sha.get(_active_gif_name) == gif_sha
        and _active_gif_speed == int(speed)
    ):
        _touch_slot_lru(_active_gif_name, is_gif=True)
        return {
            "name": _active_gif_name,
            "primed": False,
            "prime_name": _gif_prime.get(_active_gif_name) or None,
            "cached": True,
            "noop": True,
        }

    has_low_level = callable(getattr(pj, "upload", None)) and callable(getattr(pj, "_send_cmd", None))
    need_prime = bool(force_prime or prime_png_override or _active_gif_name or len(out) > 3500)
    prime_png = b""
    prime_sha = ""
    if need_prime:
        if prime_png_override:
            prime_png = prime_png_override
        else:
            try:
                prime_png = _gif_first_frame_png(out, w, h)
            except Exception:  # noqa: BLE001
                prime_png = b""
        if prime_png:
            prime_sha = _sha256_hex(prime_png)

    # 2) L1 Panel Flash Slot Cache Hit -> 0-byte CMD_SEND_FILE switch!
    cached_slot = _find_cached_gif_slot(gif_sha)
    if cached_slot and cached_slot in _slots_need_verify:
        if not await _verify_panel_file_exists(pj, cached_slot):
            _evict_slot(cached_slot)
            cached_slot = None
        else:
            _slots_need_verify.discard(cached_slot)

    if cached_slot is not None:
        primed = False
        prime_name = ""
        send_prime_cmd_slot = ""
        if need_prime and prime_png:
            if _active_img_name and _img_slot_sha.get(_active_img_name) == prime_sha:
                # Panel is already in Image Mode (8) showing the exact prime PNG!
                prime_name = _active_img_name
                primed = True
            else:
                cand_prime = _find_cached_img_slot(prime_sha, exclude=(_active_img_name,))
                if cand_prime and cand_prime in _slots_need_verify:
                    if not await _verify_panel_file_exists(pj, cand_prime):
                        _evict_slot(cand_prime)
                        cand_prime = None
                    else:
                        _slots_need_verify.discard(cand_prime)
                if cand_prime:
                    prime_name = cand_prime
                    send_prime_cmd_slot = cand_prime
                    primed = True
                else:
                    # Only the tiny prime PNG changed (e.g. dynamic countdown second override).
                    prime_name = _next_img_slot()
                    _evict_slot(prime_name)
                    show_png_fn = getattr(pj, "show_png", None)
                    if show_png_fn is not None:
                        await show_png_fn(prime_png, name=prime_name)
                    else:
                        await pj.upload(prime_name, prime_png)
                        await pj._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(prime_name))
                    _record_img_slot(prime_name, prime_sha)
                    _active_img_name = prime_name
                    _active_img_sha = prime_sha
                    _active_gif_name = ""
                    _active_gif_sha = ""
                    _active_gif_speed = -1
                    _img_staged_at.pop(prime_name, None)
                    primed = True

        if isinstance(pj, GatewayPanelClient):
            await pj.show_cached_gif(cached_slot, speed, prime_name=send_prime_cmd_slot or None)
        elif has_low_level:
            if send_prime_cmd_slot:
                await pj._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(send_prime_cmd_slot))
                await asyncio.sleep(0.02)
            await pj._send_cmd(P.Cmd.SHOW_GIF, P.show_gif_payload(cached_slot, speed))
        else:
            if send_prime_cmd_slot:
                await pj.show_png(prime_png, name=send_prime_cmd_slot)
            await pj.show_gif(out, speed, name=cached_slot)

        if prime_name:
            _gif_prime[cached_slot] = prime_name
        _touch_slot_lru(cached_slot, is_gif=True)
        _active_gif_name = cached_slot
        _active_gif_sha = gif_sha
        _active_gif_speed = int(speed)
        _active_img_name = ""
        _active_img_sha = ""
        _gif_staged_at.pop(cached_slot, None)
        return {
            "name": cached_slot,
            "primed": primed,
            "prime_name": prime_name or None,
            "cached": True,
            "noop": False,
        }

    # 3) Cache miss -> allocate LRU slot(s), upload (using v2.9.0 fast binary when available), and record SHA.
    name = _next_gif_slot()
    _evict_slot(name)
    primed = False
    prime_name = ""
    cached_prime_slot: Optional[str] = None
    already_showing_prime = False

    if need_prime and prime_png:
        if _active_img_name and _img_slot_sha.get(_active_img_name) == prime_sha:
            prime_name = _active_img_name
            already_showing_prime = True
        else:
            cached_prime_slot = _find_cached_img_slot(prime_sha, exclude=(_active_img_name,))
            if cached_prime_slot and cached_prime_slot in _slots_need_verify:
                if not await _verify_panel_file_exists(pj, cached_prime_slot):
                    _evict_slot(cached_prime_slot)
                    cached_prime_slot = None
                else:
                    _slots_need_verify.discard(cached_prime_slot)
            if cached_prime_slot:
                prime_name = cached_prime_slot
            else:
                prime_name = _next_img_slot()
                _evict_slot(prime_name)

    if isinstance(pj, GatewayPanelClient) and pj.supports_fast_media():
        fast_prime_name = "" if already_showing_prime else prime_name
        fast_prime_bytes = b"" if (already_showing_prime or cached_prime_slot) else prime_png
        fast_res = await pj.show_media_fast(
            name,
            out,
            gif_sha,
            speed,
            prime_name=fast_prime_name,
            prime_data=fast_prime_bytes,
            prime_sha=prime_sha,
        )
        if fast_res is not None:
            if prime_name and prime_sha and not cached_prime_slot and not already_showing_prime:
                _record_img_slot(prime_name, prime_sha)
            _record_gif_slot(name, gif_sha, prime_name)
            _active_gif_name = name
            _active_gif_sha = gif_sha
            _active_gif_speed = int(speed)
            _active_img_name = ""
            _active_img_sha = ""
            _gif_staged_at.pop(name, None)
            if prime_name:
                _img_staged_at.pop(prime_name, None)
            return {
                "name": name,
                "primed": bool(prime_name),
                "prime_name": prime_name or None,
                "cached": False,
                "noop": False,
                "l2_hit": bool(fast_res.get("l2_hit")),
            }

    if need_prime and prime_png:
        if already_showing_prime:
            primed = True
        elif cached_prime_slot and has_low_level:
            await pj._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(cached_prime_slot))
            _active_img_name = cached_prime_slot
            _active_img_sha = prime_sha
            _active_gif_name = ""
            _active_gif_sha = ""
            _active_gif_speed = -1
            _img_staged_at.pop(cached_prime_slot, None)
            _touch_slot_lru(cached_prime_slot, is_gif=False)
            primed = True
        else:
            show_png_fn = getattr(pj, "show_png", None)
            if show_png_fn is not None:
                await show_png_fn(prime_png, name=prime_name)
            else:
                await pj.upload(prime_name, prime_png)
                await pj._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(prime_name))
            _record_img_slot(prime_name, prime_sha)
            _active_img_name = prime_name
            _active_img_sha = prime_sha
            _active_gif_name = ""
            _active_gif_sha = ""
            _active_gif_speed = -1
            _img_staged_at.pop(prime_name, None)
            primed = True

    show_gif_fn = getattr(pj, "show_gif", None)
    if show_gif_fn is not None:
        await show_gif_fn(out, speed, name=name)
    else:
        await pj.upload(name, out)
        await pj._send_cmd(P.Cmd.SHOW_GIF, P.show_gif_payload(name, speed))
    _record_gif_slot(name, gif_sha, prime_name)
    _active_gif_name = name
    _active_gif_sha = gif_sha
    _active_gif_speed = int(speed)
    _active_img_name = ""
    _active_img_sha = ""
    _gif_staged_at.pop(name, None)
    return {
        "name": name,
        "primed": primed,
        "prime_name": prime_name or None,
        "cached": False,
        "noop": False,
    }


@app.post("/gif")
async def gif(
    file: UploadFile = File(...),
    speed: int = Form(600),
    raw: bool = Form(False),
    prime: bool = Form(False),
    prime_b64: str = Form(""),
):
    if not (0 <= speed <= 1050):
        raise HTTPException(400, "speed must be 0..1050")
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    force_prime = prime if isinstance(prime, bool) else False
    raw_b64 = (prime_b64 if isinstance(prime_b64, str) else "").strip()
    prime_override: Optional[bytes] = None
    if raw_b64:
        try:
            prime_override = base64.b64decode(raw_b64, validate=True)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"invalid prime_b64: {e}")

    async def work(pj: PixelJoy):
        if raw:
            out = data
        else:
            try:
                out = _prepare_gif(data, pj.model.width, pj.model.height)
            except Exception as e:  # noqa: BLE001
                raise HTTPException(400, f"cannot read gif: {e}")
        return await _show_gif_reliable(
            pj, out, speed,
            prime_png_override=prime_override,
            force_prime=bool(force_prime or prime_override),
        )

    res = await panel.run(work)
    return {"ok": True, "speed": speed, **(res or {})}


class ShowReq(BaseModel):
    kind: str = "image"
    name: str
    speed: int = Field(default=600, ge=0, le=1050)


@app.post("/stage")
async def stage(file: UploadFile = File(...), kind: str = Form("image"),
                fit: str = Form("stretch"), speed: int = Form(600), raw: bool = Form(False),
                prime: bool = Form(False)):
    """Upload media into an inactive panel flash slot WITHOUT changing the visible screen.

    The panel keeps playing the currently displayed GIF/PNG while the upload runs. The
    caller later switches at the exact boundary with the tiny POST /show command, so a
    1-4 s BLE upload never freezes or restarts the screen that is still playing.

    For ``kind=gif`` with ``prime=true`` the first GIF frame is also uploaded as a tiny
    PNG slot. POST /show then displays that PNG first (mode 8) and the GIF second (mode 2),
    because the AC6951C ignores a same-mode GIF->GIF SHOW_GIF.
    """
    if kind not in ("image", "gif"):
        raise HTTPException(400, "kind must be image or gif")
    if fit not in {"stretch", "contain", "cover"}:
        raise HTTPException(400, "fit must be stretch, contain or cover")
    if not (0 <= speed <= 1050):
        raise HTTPException(400, "speed must be 0..1050")
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")

    prime_on = bool(getattr(prime, "default", prime))

    async def work(pj: PixelJoy):
        w, h = pj.model.width, pj.model.height
        prime_name = ""
        prime_payload: Optional[bytes] = None
        if kind == "image":
            try:
                img = Image.open(io.BytesIO(data))
                if fit == "stretch" and img.format == "PNG" and img.mode == "RGB" and img.size == (w, h):
                    payload = data
                else:
                    img.load()
                    img = img.convert("RGB")
                    if fit == "stretch":
                        out = img if img.size == (w, h) else img.resize((w, h), Image.LANCZOS)
                    elif fit == "cover":
                        out = ImageOps.fit(img, (w, h), Image.LANCZOS)
                    else:
                        out = Image.new("RGB", (w, h), (0, 0, 0))
                        copy = img.copy()
                        copy.thumbnail((w, h), Image.LANCZOS)
                        out.paste(copy, ((w - copy.width) // 2, (h - copy.height) // 2))
                    buf = io.BytesIO()
                    out.save(buf, "PNG")
                    payload = buf.getvalue()
            except HTTPException:
                raise
            except Exception as e:  # noqa: BLE001
                raise HTTPException(400, f"cannot read image: {e}")
            name = _next_img_slot()
        else:
            if raw:
                payload = data
            else:
                try:
                    payload = _prepare_gif(data, w, h)
                except Exception as e:  # noqa: BLE001
                    raise HTTPException(400, f"cannot read gif: {e}")
            name = _next_gif_slot()
            if prime_on:
                try:
                    prime_payload = _gif_first_frame_png(payload, w, h)
                    prime_name = _next_img_slot()
                except Exception as e:  # noqa: BLE001
                    raise HTTPException(400, f"cannot read gif first frame: {e}")
        _evict_slot(name)
        await pj.upload(name, payload)
        if kind == "gif" and prime_payload is not None:
            _evict_slot(prime_name)
            await pj.upload(prime_name, prime_payload)
            _record_img_slot(prime_name, _sha256_hex(prime_payload))
            _img_staged_at[prime_name] = time.time()
            old_prime = _gif_prime.get(name)
            if old_prime and old_prime != prime_name:
                _img_staged_at.pop(old_prime, None)
            _gif_prime[name] = prime_name
        elif kind == "gif":
            _gif_prime.pop(name, None)
        if kind == "gif":
            _record_gif_slot(name, _sha256_hex(payload), prime_name)
            _gif_staged_at[name] = time.time()
        else:
            _record_img_slot(name, _sha256_hex(payload))
            _img_staged_at[name] = time.time()
        return {"ok": True, "kind": kind, "name": name, "bytes": len(payload),
                "speed": speed, "prime_name": prime_name or None,
                "prime_builtin": bool(kind == "gif" and prime_name),
                "prime_bytes": len(prime_payload) if prime_payload else 0}

    return await panel.run(work)


@app.post("/show")
async def show_staged(req: ShowReq):
    """Atomically display media already uploaded with POST /stage (tiny BLE command)."""
    if req.kind not in ("image", "gif"):
        raise HTTPException(400, "kind must be image or gif")
    if not re.fullmatch(r"(?:img|dyn)\d{6}", req.name):
        raise HTTPException(400, "bad staged media name")

    async def work(pj: PixelJoy):
        global _active_img_name, _active_gif_name, _active_img_sha, _active_gif_sha, _active_gif_speed
        primed = False
        prime_ack = None
        if req.kind == "gif":
            prime_name = _gif_prime.get(req.name)
            if prime_name:
                if _active_img_name != prime_name:
                    prime_ack = await _send_cmd_acked(
                        pj, P.Cmd.SHOW_IMG, P.show_img_payload(prime_name))
                    await asyncio.sleep(0.02)
                else:
                    prime_ack = True
                primed = True
                _active_img_name = prime_name
                _active_img_sha = _img_slot_sha.get(prime_name, "")
                _active_gif_name = ""
                _active_gif_sha = ""
                _active_gif_speed = -1
                _img_staged_at.pop(prime_name, None)
            acked = await _send_cmd_acked(
                pj, P.Cmd.SHOW_GIF, P.show_gif_payload(req.name, req.speed))
            if prime_ack is False:
                acked = False
            _active_gif_name = req.name
            _active_gif_sha = _gif_slot_sha.get(req.name, "")
            _active_gif_speed = int(req.speed)
            _active_img_name = ""
            _active_img_sha = ""
            _gif_staged_at.pop(req.name, None)
        else:
            acked = await _send_cmd_acked(
                pj, P.Cmd.SHOW_IMG, P.show_img_payload(req.name))
            _active_img_name = req.name
            _active_img_sha = _img_slot_sha.get(req.name, "")
            _active_gif_name = ""
            _active_gif_sha = ""
            _active_gif_speed = -1
            _img_staged_at.pop(req.name, None)
        return {"ok": True, "kind": req.kind, "name": req.name,
                "primed": primed, "acked": acked}

    return await panel.run(work)


@app.post("/clock")
async def clock(req: ClockReq):
    await panel.run(lambda pj: pj.show_clock(req.style, req.h24, req.date, parse_color(req.color)))
    return {"ok": True}


@app.post("/raw")
async def raw(req: RawReq):
    payload = bytes.fromhex(re.sub(r"\s+", "", req.payload)) if req.payload else b""
    if len(payload) + 3 > 0xFF:
        raise HTTPException(400, "payload too large for a single frame")

    async def work(pj: PixelJoy):
        await pj._write(P.frame(req.cmd, payload))
        replies = await pj.drain(req.wait)
        return [{"head": hex(r.head), "cmd": hex(r.cmd), "payload": r.payload.hex(" ")} for r in replies]

    replies = await panel.run(work)
    return {"ok": True, "replies": replies}


class GatewayTransportReq(BaseModel):
    transport: str = "local"


class GatewayConfigReq(BaseModel):
    ip: str = ""


class GatewayScanReq(BaseModel):
    timeout_ms: int = 4000


class GatewayConnectReq(BaseModel):
    address: str
    name: Optional[str] = None


async def _gateway_public_status() -> dict:
    st = _load_bridge_state()
    url = normalize_gateway_url(st.get("gateway_url") or "")
    if url:
        if gateway_client.base_url != url:
            gateway_client.set_url(url)
        # The heartbeat loop already refreshes gateway status every 3 s; reuse it so
        # UI polling never stalls behind a BLE upload on the single-threaded ESP.
        gw = gateway_client.snapshot() if gateway_client.fresh(12.0) else await gateway_client.status(timeout=6.0)
    else:
        gw = {"online": False, "error": "IP шлюза не указан"}
    try:
        pinfo = panel.info()
    except Exception:  # noqa: BLE001
        pinfo = {"connected": False}
    return {
        "transport": panel_transport(),
        "gateway_url": url,
        "gateway_ip": gateway_host(url),
        "gateway": gw,
        "connected": bool(gw.get("online")),
        "panel": pinfo,
        "last": {"name": st.get("name"), "address": st.get("address"), "auto": bool(st.get("auto"))},
    }


@app.get("/gateway")
async def gateway_status():
    return await _gateway_public_status()


async def _reconnect_after_transport_switch() -> None:
    st = _load_bridge_state()
    if not st.get("auto") or not st.get("address"):
        return
    try:
        async with panel.lock:
            st = _load_bridge_state()
            if not panel.connected and st.get("auto"):
                await panel._open(st.get("name"), st.get("address"), 6.0)
                log.info("transport %s: reconnected to %s", panel_transport(), st.get("name") or st.get("address"))
    except Exception as e:  # noqa: BLE001
        log.warning("transport %s: reconnect failed: %s", panel_transport(), e)


@app.post("/gateway/config")
async def gateway_set_config(req: GatewayConfigReq):
    url = normalize_gateway_url(req.ip)
    if not url:
        raise HTTPException(400, "неверный IP шлюза")
    st = _load_bridge_state()
    old = normalize_gateway_url(st.get("gateway_url") or "")
    st["gateway_url"] = url
    st.pop("gateway_token", None)
    if not panel.connected or isinstance(panel.pj, GatewayPanelClient):
        st["transport"] = "gateway"
    _save_bridge_state(st)
    gateway_client.set_url(url)
    if old != url:
        async with panel.lock:
            if panel.connected and isinstance(panel.pj, GatewayPanelClient):
                log.info("gateway IP changed; reconnecting panel via new gateway")
                panel.pj = None
                panel.firmware = None
                _reset_slot_state()
    out = await _gateway_public_status()
    gw = out.get("gateway") or {}
    gwp = gw.get("panel") if isinstance(gw, dict) else None
    if (
        isinstance(gwp, dict)
        and gwp.get("connected")
        and gwp.get("address")
        and not panel.connected
    ):
        st = _load_bridge_state()
        st["transport"] = "gateway"
        st["address"] = str(gwp["address"]).strip().lower()
        st["name"] = str(gwp.get("name") or st.get("name") or "P0AE").strip()
        st["auto"] = True
        _save_bridge_state(st)
        out["transport"] = "gateway"
        out["last"] = {"name": st["name"], "address": st["address"], "auto": True}
    if panel_transport() == "gateway" and not panel.connected:
        asyncio.create_task(_reconnect_after_transport_switch())
    out["ok"] = True
    return out


@app.post("/gateway/scan")
async def gateway_scan(req: GatewayScanReq):
    url = gateway_url()
    if not url:
        raise HTTPException(400, "IP шлюза не указан")
    if gateway_client.base_url != url:
        gateway_client.set_url(url)
    timeout_ms = max(2000, min(int(req.timeout_ms or 4000), 10000))
    # BLE scan needs the panel link free; release our gateway connection if it was active
    # and pause auto-reconnect BEFORE closing so the auto-loop cannot race the scan.
    st0 = _load_bridge_state()
    st0["auto"] = False
    _save_bridge_state(st0)
    async with panel.lock:
        if panel.connected and isinstance(panel.pj, GatewayPanelClient):
            await panel._close()
    try:
        res = await gateway_client.call("scan", timeout=timeout_ms / 1000.0 + 12.0, timeout_ms=timeout_ms)
    except GatewayError as e:
        raise HTTPException(503 if e.kind == "offline" else 409, str(e))
    models = P.load_models()
    devices = []
    for d in res.get("devices") or []:
        nm = (d.get("name") or "").strip()
        if not nm:
            continue
        m = _model_from_adv(nm, d.get("uuids") or [], models)
        if m is None:
            continue  # only PixelJoy panels are selectable
        devices.append({
            "name": nm,
            "address": d.get("address"),
            "rssi": d.get("rssi"),
            "model": {"pid": m.pid, "width": m.width, "height": m.height, "chip": m.chip},
        })
    devices.sort(key=lambda x: x.get("rssi") or -999, reverse=True)
    return {"ok": True, "devices": devices}


@app.post("/gateway/connect")
async def gateway_connect(req: GatewayConnectReq):
    address = (req.address or "").strip().lower()
    name = (req.name or "").strip()
    if not address or ":" not in address:
        raise HTTPException(400, "неверный BLE-адрес устройства")
    url = gateway_url()
    if not url:
        raise HTTPException(400, "IP шлюза не указан")
    if gateway_client.base_url != url:
        gateway_client.set_url(url)
    st = _load_bridge_state()
    st["transport"] = "gateway"
    st["auto"] = True
    st["address"] = address
    st["name"] = name or st.get("name") or "P0AE"
    _save_bridge_state(st)
    async with panel.lock:
        if panel.connected:
            await panel._close()
        try:
            await panel._open_gateway(st.get("name"), address, 6.0)
        except PixelJoyError as e:
            raise HTTPException(404, str(e))
        except GatewayError as e:
            raise HTTPException(502, str(e))
    out = await _gateway_public_status()
    out["ok"] = True
    return out


@app.post("/gateway/ota")
async def gateway_ota(file: UploadFile = File(...)):
    import httpx

    url = gateway_url()
    if not url:
        raise HTTPException(400, "IP шлюза не указан")
    data = await file.read()
    if len(data) < 65536 or data[0] != 0xE9:
        raise HTTPException(400, "некорректный файл прошивки ESP32 (.bin должен начинаться с 0xE9)")
    async with panel.lock:
        panel.pj = None
        panel.firmware = None
        _reset_slot_state()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=8.0)) as hc:
            r = await hc.post(
                f"{url}/ota",
                files={"firmware": (file.filename or "firmware.bin", data, "application/octet-stream")},
            )
    except httpx.HTTPError as e:
        raise HTTPException(502, f"ошибка передачи прошивки на шлюз: {e}")
    if r.status_code == 404:
        raise HTTPException(
            409,
            "на шлюзе сейчас прошивка без OTA (< v2.6.1) — один раз прошейте v2.6.1 по USB, дальше обновления пойдут по Wi‑Fi",
        )
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {"ok": r.status_code < 400, "raw": r.text}
    if not body.get("ok"):
        raise HTTPException(502, str(body.get("error") or "OTA не удалось"))
    return {"ok": True, "size": len(data)}


@app.post("/gateway/alarms")
async def gateway_sync_alarms(payload: dict):
    global _cached_alarm_sync
    _cached_alarm_sync = dict(payload or {})
    url = gateway_url()
    if not url:
        return {"ok": True, "synced": False}
    if gateway_client.base_url != url:
        gateway_client.set_url(url)
    try:
        res = await gateway_client.call("sync_alarms", timeout=6.0, **_cached_alarm_sync)
        return {"ok": True, "synced": True, "active_count": res.get("active_count", 0)}
    except Exception as e:  # noqa: BLE001
        log.debug("gateway sync_alarms deferred: %s", e)
        return {"ok": True, "synced": False}


@app.post("/gateway/sleep")
async def gateway_sync_sleep(payload: dict):
    global _cached_sleep_sync
    _cached_sleep_sync = dict(payload or {})
    url = gateway_url()
    if not url:
        return {"ok": True, "synced": False}
    if gateway_client.base_url != url:
        gateway_client.set_url(url)
    try:
        res = await gateway_client.call("sync_sleep", timeout=6.0, **_cached_sleep_sync)
        return {"ok": True, "synced": True, "enabled": bool(res.get("enabled")) if isinstance(res, dict) else False}
    except Exception as e:  # noqa: BLE001
        log.debug("gateway sync_sleep deferred: %s", e)
        return {"ok": True, "synced": False}


@app.post("/gateway/lang")
async def gateway_set_lang(payload: dict):
    lang = "ru" if str((payload or {}).get("lang") or "en").strip().lower() == "ru" else "en"
    url = gateway_url()
    if not url:
        return {"ok": True, "lang": lang, "synced": False}
    if gateway_client.base_url != url:
        gateway_client.set_url(url)
    try:
        res = await gateway_client.call("set_lang", timeout=6.0, lang=lang)
        return {"ok": True, "lang": res.get("lang", lang) if isinstance(res, dict) else lang, "synced": True}
    except Exception as e:  # noqa: BLE001
        log.debug("gateway set_lang deferred: %s", e)
        return {"ok": True, "lang": lang, "synced": False}


@app.post("/gateway/transport")
async def gateway_set_transport(req: GatewayTransportReq):
    """Switch transport immediately; BLE reconnect runs in the background."""
    transport = (req.transport or "").strip().lower()
    if transport not in ("local", "gateway"):
        raise HTTPException(400, "transport must be 'local' or 'gateway'")
    async with panel.lock:
        if panel.connected:
            await panel._close()
        st = _load_bridge_state()
        changed = st.get("transport") != transport
        st["transport"] = transport
        _save_bridge_state(st)
    if changed or not panel.connected:
        asyncio.create_task(_reconnect_after_transport_switch())
    out = await _gateway_public_status()
    out["ok"] = True
    return out


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=os.environ.get("BRIDGE_HOST", "127.0.0.1"),
        port=int(os.environ.get("BRIDGE_PORT", "8765")),
        log_level="info",
    )

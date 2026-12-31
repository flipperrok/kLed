"""BLE / ESP32-gateway bridge client with built-in in-container bridge support.

By default (``BLE_BRIDGE_URL=embedded`` or unset), kLed runs the bridge directly inside
the same FastAPI container via ASGI transport, storing state in ``/data/bridge_state.json`` —
no external host ``bridge.py`` process is required for the ESP32 BLE gateway.

If ``BLE_BRIDGE_URL`` points to an external host bridge (for macOS CoreBluetooth without an
ESP32 gateway) and that host bridge is unreachable, kLed automatically falls back to the
built-in embedded bridge so the ESP32 gateway can always be configured and used from Docker.
"""
from __future__ import annotations

import os
from typing import Any

import httpx

_RAW_URL = (os.environ.get("BLE_BRIDGE_URL") or "embedded").strip().rstrip("/")
_FORCE_EMBEDDED = _RAW_URL.lower() in ("", "embedded", "internal", "local", "inproc")
BASE_URL = "http://embedded-bridge" if _FORCE_EMBEDDED else _RAW_URL

_ext_client: httpx.AsyncClient | None = (
    None
    if _FORCE_EMBEDDED
    else httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(120.0, connect=2.5))
)
_emb_client: httpx.AsyncClient | None = None
_use_embedded: bool = _FORCE_EMBEDDED


class BridgeError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _get_embedded_client() -> httpx.AsyncClient:
    global _emb_client
    from bridge import bridge as embedded_bridge

    embedded_bridge.ensure_started()
    if _emb_client is None:
        transport = httpx.ASGITransport(app=embedded_bridge.app)
        _emb_client = httpx.AsyncClient(
            transport=transport,
            base_url="http://embedded-bridge",
            timeout=httpx.Timeout(120.0, connect=5.0),
        )
    return _emb_client


async def _request(method: str, path: str, **kw: Any) -> httpx.Response:
    global _use_embedded
    if not _use_embedded and _ext_client is not None:
        try:
            return await _ext_client.request(method, path, **kw)
        except httpx.HTTPError:
            # External host bridge is not running (e.g. standalone Docker server or asleep host):
            # seamlessly switch to the built-in container bridge.
            _use_embedded = True
    try:
        c = _get_embedded_client()
        return await c.request(method, path, **kw)
    except httpx.HTTPError as e:
        raise BridgeError(503, f"BLE-мост недоступен: {e}")


async def call(method: str, path: str, **kw: Any) -> Any:
    r = await _request(method, path, **kw)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:  # noqa: BLE001
            detail = r.text
        raise BridgeError(r.status_code, str(detail))
    return r.json()


async def status() -> dict:
    if _use_embedded:
        from bridge import bridge as embedded_bridge

        embedded_bridge.ensure_started()
        return embedded_bridge.panel.info()
    return await call("GET", "/status")


async def panel_size() -> tuple[int, int]:
    try:
        st = await status()
        if st.get("connected"):
            m = st["model"]
            return int(m["width"]), int(m["height"])
    except BridgeError:
        pass
    return 64, 16


async def post_json(path: str, payload: dict) -> Any:
    return await call("POST", path, json=payload)


async def call_raw(method: str, path: str, **kw: Any) -> httpx.Response:
    r = await _request(method, path, **kw)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:  # noqa: BLE001
            detail = r.text
        raise BridgeError(r.status_code, str(detail))
    return r

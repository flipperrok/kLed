"""HTTP client for the ESP32 BLE gateway.

The ESP32 gateway is a tiny LAN HTTP server (default port 80). The user enters
its IP in the kLed web UI; the bridge stores it in ``bridge_state.json`` as
``gateway_url`` (e.g. ``http://10.0.0.194``) and talks to it with JSON-RPC over
``POST /rpc`` plus ``GET /status``.

A background heartbeat (``op=heartbeat`` every 3 s) marks the gateway as
*adopted* on its e-paper display while kLed is connected to it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("kled-bridge")

SYSTEM_KEYS = (
    "fw", "chip", "display", "mac", "ip", "rssi", "adopted", "panel",
    "scanning", "uptime", "auto_alarm", "auto_sleep", "ota",
    "heap", "psram_free", "psram_size", "fast_media",
)


class GatewayError(RuntimeError):
    def __init__(self, detail: str, kind: str = "gateway"):
        super().__init__(detail)
        self.kind = kind


def normalize_gateway_url(value: Any) -> str:
    """Accept '10.0.0.194', '10.0.0.194:80' or 'http://10.0.0.194/' -> canonical base URL."""
    s = str(value or "").strip()
    if not s:
        return ""
    if any(ch.isspace() for ch in s):
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        p = urlsplit(s)
        host = p.hostname or ""
        port = p.port
    except Exception:  # noqa: BLE001
        return ""
    if p.scheme not in ("http",) or not host:
        return ""
    if not all(ch.isalnum() or ch in ".-:" for ch in host):
        return ""
    if port and port != 80:
        return f"http://{host}:{port}"
    return f"http://{host}"


def gateway_host(url: str) -> str:
    try:
        p = urlsplit(url or "")
        if not p.hostname:
            return ""
        return f"{p.hostname}:{p.port}" if p.port and p.port != 80 else p.hostname
    except Exception:  # noqa: BLE001
        return ""


class GatewayHttpClient:
    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = normalize_gateway_url(base_url or "")
        self._client = httpx.AsyncClient()
        self._lock = asyncio.Lock()
        self.info: dict = {}
        self.online = False
        self.last_ok = 0.0
        self.last_status_ok = 0.0
        self.last_error = ""

    def set_url(self, base_url: str) -> None:
        self.base_url = base_url
        self.online = False
        self.info = {}
        self.last_ok = 0.0
        self.last_status_ok = 0.0
        self.last_error = ""

    def _absorb(self, res: dict) -> None:
        info = dict(self.info)
        for k in SYSTEM_KEYS:
            if k in res:
                info[k] = res.get(k)
        self.info = info

    async def call(self, op: str, timeout: float = 15.0, **params: Any) -> dict:
        if not self.base_url:
            raise GatewayError("IP шлюза не указан", "offline")
        payload = {"op": op, **params}
        async with self._lock:
            try:
                r = await self._client.post(
                    self.base_url + "/rpc",
                    json=payload,
                    headers={"Connection": "close"},
                    timeout=httpx.Timeout(timeout + 8.0, connect=4.0),
                )
            except httpx.HTTPError as e:
                self.online = False
                self.last_error = f"нет связи со шлюзом {gateway_host(self.base_url)} ({e.__class__.__name__})"
                raise GatewayError(self.last_error, "offline") from e
        if r.status_code != 200:
            self.online = False
            self.last_error = f"шлюз ответил HTTP {r.status_code}"
            raise GatewayError(self.last_error, "gateway")
        try:
            res = r.json()
        except Exception as e:  # noqa: BLE001
            raise GatewayError("шлюз вернул некорректный ответ", "gateway") from e
        if not isinstance(res, dict):
            raise GatewayError("шлюз вернул некорректный ответ", "gateway")
        if not res.get("ok", False):
            raise GatewayError(str(res.get("error") or f"gateway {op} failed"), str(res.get("kind") or "device"))
        self._absorb(res)
        if self.info:
            self.info["adopted"] = True
        now = time.time()
        self.online = True
        self.last_ok = now
        if op in ("heartbeat", "adopt", "status"):
            self.last_status_ok = now
        self.last_error = ""
        return res

    async def _call_timed(self, op: str, timeout: float, **params):
        t0 = time.time()
        try:
            return await self.call(op, timeout=timeout, **params)
        finally:
            dt = time.time() - t0
            if dt > 1.5:
                log.info("gateway call %s took %.2fs", op, dt)

    async def post_binary(
        self,
        path: str,
        body: bytes,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 20.0,
    ) -> dict:
        """Stream raw binary media to a v2.9.0+ gateway endpoint (e.g. POST /panel/show_media)."""
        if not self.base_url:
            raise GatewayError("IP шлюза не указан", "offline")
        t0 = time.time()
        req_headers = {
            "Content-Type": "application/octet-stream",
            "Connection": "close",
            **(headers or {}),
        }
        async with self._lock:
            try:
                r = await self._client.post(
                    self.base_url + path,
                    params=params,
                    content=body,
                    headers=req_headers,
                    timeout=httpx.Timeout(timeout + 8.0, connect=4.0),
                )
            except httpx.HTTPError as e:
                self.online = False
                self.last_error = f"нет связи со шлюзом {gateway_host(self.base_url)} ({e.__class__.__name__})"
                raise GatewayError(self.last_error, "offline") from e
        dt = time.time() - t0
        if dt > 1.5:
            log.info("gateway binary %s (%d B) took %.2fs", path, len(body), dt)
        if r.status_code == 404:
            raise GatewayError(f"шлюз не поддерживает {path}", "unsupported")
        if r.status_code != 200:
            self.online = False
            self.last_error = f"шлюз ответил HTTP {r.status_code}"
            raise GatewayError(self.last_error, "gateway")
        try:
            res = r.json()
        except Exception as e:  # noqa: BLE001
            raise GatewayError("шлюз вернул некорректный ответ", "gateway") from e
        if not isinstance(res, dict):
            raise GatewayError("шлюз вернул некорректный ответ", "gateway")
        if not res.get("ok", False):
            raise GatewayError(str(res.get("error") or f"gateway {path} failed"), str(res.get("kind") or "device"))
        self._absorb(res)
        if self.info:
            self.info["adopted"] = True
        now = time.time()
        self.online = True
        self.last_ok = now
        self.last_error = ""
        return res

    async def status(self, timeout: float = 6.0) -> dict:
        if not self.base_url:
            return {"online": False, "error": "IP шлюза не указан"}
        try:
            async with self._lock:
                r = await self._client.get(self.base_url + "/status", headers={"Connection": "close"},
                                           timeout=httpx.Timeout(timeout, connect=4.0))
            r.raise_for_status()
            res = r.json()
            if not isinstance(res, dict):
                raise ValueError("bad json")
            self._absorb(res)
            now = time.time()
            self.online = True
            self.last_ok = now
            self.last_status_ok = now
            self.last_error = ""
            return {"online": True, **self.info}
        except Exception as e:  # noqa: BLE001
            self.online = False
            self.last_error = f"нет связи со шлюзом {gateway_host(self.base_url)}"
            log.debug("gateway status failed: %r", e)
            return {"online": False, "error": self.last_error}

    def snapshot(self) -> dict:
        # Wi-Fi/BLE coexistence can delay a single heartbeat by a few seconds; keep the
        # gateway "online" while the last successful RPC/heartbeat is recent.
        fresh = self.fresh(12.0)
        out = {"online": bool(fresh), **self.info}
        if self.last_error and not fresh:
            out["error"] = self.last_error
        return out

    def fresh(self, max_age: float = 12.0) -> bool:
        return self.last_ok > 0 and (time.time() - self.last_ok) <= max_age

    def status_fresh(self, max_age: float = 15.0) -> bool:
        return self.last_status_ok > 0 and (time.time() - self.last_status_ok) <= max_age

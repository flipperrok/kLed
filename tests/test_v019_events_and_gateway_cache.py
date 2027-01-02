"""Regression tests for kLed v0.19.0 & ESP32 gateway v2.9.0:
- Single compiled GIF (`Title -> Icon & N days`, <= 25.5 KB, delay_cs <= 3000, readable prime)
  for every >=24h / past event, plus 0-BLE single-event hardware looping until day change;
- 8-slot SHA-256 LRU panel flash cache (`dyn000001..dyn000008`, `img000001..img000008`):
  Cycle 1 uploads, Cycle 2+ sends 0 `CMD_SEND_FILE` uploads across 5-event rotation and
  5-step Playlist, active-SHA no-op, and disconnect cache reset;
- Both `GatewayPanelClient` modes: v2.9.0 binary `/panel/show_media` + `show_cached` +
  PSRAM L2 `show_by_hash`, and transparent fallback to `/rpc` on v2.6.3 / v2.8.2 gateways;
- All 3 v0.18.0 bugfixes (`/api/panel/live` sub_stage key, static PNG routing, `_events_lock`).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image
from starlette.datastructures import Headers, UploadFile

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_event_transitions import (  # noqa: E402
    W, H, _FakeTime, _Scenario, _gif_frames, _gif_gce_delays_cs, _same,
)
from test_event_enabled_and_yearly import _IsolatedDataDir  # noqa: E402
from app import astro, eco, extras, main, weather  # noqa: E402
from bridge import bridge as bmod  # noqa: E402
from bridge.gateway import GatewayError  # noqa: E402
from pixeljoy import protocol as P  # noqa: E402

BASE_NOW = datetime(2027, 1, 2, 12, 0, 0)

# Neutral test events matching 31-32 px short titles and 83-84 px scrolling titles across
# 4, 129, 146, 191, 364, and 409 days.
EV_XMAS_BANG = {
    "id": "ev_xmas", "name": "Рождество !", "date": "2027-01-07", "time": "00:00",
    "icon": "gift", "color": "16a34a", "yearly": True, "enabled": True,
}
EV_SUMMER = {
    "id": "ev_summer", "name": "Лето", "date": "2027-05-12", "time": "00:00",
    "icon": "gift", "color": "8b5cf6", "yearly": True, "enabled": True,
}
EV_SEA = {
    "id": "ev_sea", "name": "Море", "date": "2027-05-29", "time": "00:00",
    "icon": "case", "color": "ff8c24", "yearly": True, "enabled": True,
}
EV_DACHA = {
    "id": "ev_dacha", "name": "Дача", "date": "2027-07-13", "time": "00:00",
    "icon": "tree", "color": "ff6b6b", "yearly": True, "enabled": True,
}
EV_WINTER = {
    "id": "ev_winter", "name": "Зима", "date": "2028-02-16", "time": "00:00",
    "icon": "star", "color": "2563eb", "yearly": True, "enabled": True,
}
EV_NY_BANG = {
    "id": "ev_ny", "name": "Новый год !", "date": "2028-01-01", "time": "00:00",
    "icon": "tree", "color": "fefb00", "yearly": True, "enabled": True,
}


def _lit_pixels(im: Image.Image, x0: int = 0, x1: int = W) -> int:
    rgb = im.convert("RGB")
    return sum(1 for x in range(x0, x1) for y in range(H) if rgb.getpixel((x, y)) != (0, 0, 0))


class _LowLevelSimPanel:
    """Protocol-accurate AC6951C panel simulator recording raw SEND_FILE uploads vs SHOW_IMG/SHOW_GIF."""

    def __init__(self):
        self.model = type("M", (), {"width": W, "height": H, "pid": "P0AE", "chip": "AC6951C"})()
        self.flash_files: dict[str, bytes] = {}
        self.uploads: list[tuple[str, int]] = []
        self.commands: list[tuple[int, str]] = []
        self.mode: str = ""
        self.active_slot: str = ""
        self.ignored_same_mode_gif: int = 0

    async def upload(self, name: str, data: bytes) -> None:
        self.flash_files[name] = bytes(data)
        self.uploads.append((name, len(data)))

    async def _send_cmd(self, cmd: int, payload: bytes) -> None:
        nlen = payload[1] if len(payload) >= 2 else 0
        slot = payload[2:2 + nlen].decode("ascii", "ignore") if len(payload) >= 2 + nlen else ""
        self.commands.append((cmd, slot))
        if cmd == P.Cmd.SHOW_IMG:
            assert slot in self.flash_files, f"SHOW_IMG on missing flash slot {slot}"
            self.mode = "img"
            self.active_slot = slot
        elif cmd == P.Cmd.SHOW_GIF:
            assert slot in self.flash_files, f"SHOW_GIF on missing flash slot {slot}"
            if self.mode == "gif":
                self.ignored_same_mode_gif += 1
            self.mode = "gif"
            self.active_slot = slot

    async def show_png(self, png: bytes, name: str | None = None) -> None:
        nm = name or "img000001"
        await self.upload(nm, png)
        await self._send_cmd(P.Cmd.SHOW_IMG, P.show_img_payload(nm))

    async def show_gif(self, gif: bytes, speed: int = 600, name: str | None = None) -> None:
        nm = name or "dyn000001"
        await self.upload(nm, gif)
        await self._send_cmd(P.Cmd.SHOW_GIF, P.show_gif_payload(nm, speed))


class SingleCombinedEventGifTest(unittest.IsolatedAsyncioTestCase):
    def test_combined_gifs_order_cap_int16_delays_and_full_scroll_exit(self):
        cfg6 = {"font": "pixel", "color": "ffb020", "duration": 6}
        cfg60 = {"font": "pixel", "color": "ffb020", "duration": 60}

        # Verify neutral short titles are 31-32 px and long titles are 83-84 px.
        for short_ev in (EV_SUMMER, EV_SEA, EV_DACHA, EV_WINTER):
            w = extras.event_title_mask(cfg6, short_ev["name"]).width
            self.assertIn(w, (31, 32), f"{short_ev['name']} width={w}")
        self.assertGreater(extras.event_title_mask(cfg6, EV_XMAS_BANG["name"]).width, W)
        self.assertGreater(extras.event_title_mask(cfg6, EV_NY_BANG["name"]).width, W)

        cases = [
            (EV_XMAS_BANG, 4, True, False),
            (EV_SUMMER, 129, False, True),
            (EV_SEA, 146, False, True),
            (EV_DACHA, 191, False, True),
            (EV_NY_BANG, 364, True, True),
            (EV_WINTER, 409, False, True),
        ]
        for ev, days, title_scrolls, days_scrolls in cases:
            with self.subTest(name=ev["name"], days=days):
                m = extras.build_event_full_days_media(ev, cfg6, days, False, "ru", hold_tail=True)
                self.assertLessEqual(len(m["gif"]), 25500)
                self.assertEqual(m["title_scrolls"], title_scrolls)
                self.assertEqual(m["days_scrolls"], days_scrolls)
                gce_cs = _gif_gce_delays_cs(m["gif"])
                self.assertTrue(all(2 <= cs <= 3000 for cs in gce_cs))

                frames, delays = _gif_frames(m["gif"])
                if not title_scrolls:
                    # Frame 0 is the centered static title (NEVER black, NEVER an empty icon!).
                    expected_title = extras.render_event_title_frame(ev, cfg6)
                    self.assertTrue(_same(frames[0], expected_title))
                    self.assertGreaterEqual(delays[0], 5900)
                    self.assertEqual(m["prime_png"], b"")
                else:
                    # Cold upload supplies readable prime_png at x=1 (first characters lit, non-black!).
                    self.assertTrue(m["prime_png"])
                    prime_im = Image.open(io.BytesIO(m["prime_png"])).convert("RGB")
                    self.assertGreater(_lit_pixels(prime_im, 0, W), 40)
                    # Title scrolls completely off the left edge (blank frame) before icon+days starts.
                    blank_exit_idx = next(
                        (i for i, fr in enumerate(frames) if i > 10 and _lit_pixels(fr, 0, W) == 0),
                        None,
                    )
                    self.assertIsNotNone(blank_exit_idx, "scrolling title must reach full blank exit frame")
                    self.assertGreater(_lit_pixels(frames[blank_exit_idx + 1], 0, 14), 20)

                if days_scrolls:
                    # Scrolling day term reveals text in x=15..63 mid-pass and exits completely at the end.
                    self.assertTrue(any(_lit_pixels(fr, 15, W) > 30 for fr in frames))
                    self.assertGreater(_lit_pixels(frames[-1], 0, 14), 20)
                    self.assertEqual(_lit_pixels(frames[-1], 15, W), 0)
                else:
                    expected_days = extras._event_days_frame(ev, cfg6, days, False, "ru")
                    self.assertTrue(_same(frames[-1], expected_days))

        # Extreme duration=60 s keeps every GCE delay_cs <= 3000 (AC6951C signed int16_t safe).
        m60 = extras.build_event_full_days_media(EV_SUMMER, cfg60, 4, False, "ru", hold_tail=False)
        self.assertLessEqual(len(m60["gif"]), 25500)
        cs60 = _gif_gce_delays_cs(m60["gif"])
        self.assertTrue(all(cs <= 3000 for cs in cs60))
        self.assertEqual(sum(cs60) * 10, 120000)

    async def test_single_enabled_days_event_uploads_once_and_loops_with_zero_ble_until_day_decrement(self):
        # 364 days + 20 seconds remaining -> crosses from 364 days to 363 days after 20 s!
        now0 = datetime(2027, 1, 1, 23, 59, 40)
        ev = {**EV_NY_BANG, "date": "2028-01-01", "time": "00:00"}
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [ev], now0, duration=6, countdown_lead_min=10) as sc:
                await main._push_events()
                await sc.settle()
                self.assertEqual(len(sc.bridge.uploads), 1)
                first_up = sc.bridge.uploads[0]
                self.assertEqual(first_up["name"], "event.gif")
                # Cold upload prime_png for scrolling "Новый год !" must be readable (non-black!).
                self.assertTrue(first_up["prime_png"])
                self.assertGreater(_lit_pixels(Image.open(io.BytesIO(first_up["prime_png"]))), 40)

                # Across the next 16 s (multiple ticks while hardware loops the GIF), ZERO BLE uploads!
                while sc.clock.t < first_up["end"] + 16.0:
                    await main._push_events()
                    await sc.settle()
                    sc.clock.t += 0.25
                self.assertEqual(len(sc.bridge.uploads), 1, "single >=24h event must loop in hardware with 0 BLE")

                # Advance past midnight (day count drops 364 -> 363) and finish current loop pass:
                while sc.clock.t < first_up["end"] + 35.0:
                    await main._push_events()
                    await sc.settle()
                    if extras.load_events().get("stage_val") == 363:
                        break
                    sc.clock.t += 0.25
                self.assertEqual(extras.load_events().get("stage_val"), 363)
                self.assertEqual(len(sc.bridge.uploads), 2)
                self.assertEqual(sc.bridge.frozen_early, [])


class EightSlotSha256BridgeCacheTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old_pj, self.old_found, self.old_lock = bmod.panel.pj, bmod.panel.found, bmod.panel.lock
        self.sim = _LowLevelSimPanel()
        bmod.panel.pj = self.sim
        bmod.panel.found = type("F", (), {"model": self.sim.model, "name": "P0AE", "address": "a4:00:00:00:00:01"})()
        bmod.panel.lock = asyncio.Lock()
        bmod._reset_slot_state()

    async def asyncTearDown(self):
        bmod.panel.pj, bmod.panel.found, bmod.panel.lock = self.old_pj, self.old_found, self.old_lock
        bmod._reset_slot_state()

    async def test_five_events_rotation_uploads_only_on_first_cycle_and_zero_uploads_on_second_cycle(self):
        five_events = [EV_XMAS_BANG, EV_SUMMER, EV_SEA, EV_DACHA, EV_WINTER]
        clk = _FakeTime()
        old_data, old_ev = extras.DATA_DIR, extras.EVENTS_FILE
        with tempfile.TemporaryDirectory() as tmp:
            try:
                extras.DATA_DIR = Path(tmp)
                extras.EVENTS_FILE = Path(tmp) / "events.json"
                main._reset_event_prefetch_cache()
                extras.save_events({
                    "active": True, "font": "pixel", "color": "ffb020",
                    "duration": 6, "countdown_lead_min": 30, "items": five_events,
                })
                fake_time = mock.Mock()
                fake_time.time.side_effect = clk.time
                fake_time.perf_counter.side_effect = clk.perf_counter

                async def real_embedded_call(method: str, path: str, **kw):
                    transport = httpx.ASGITransport(app=bmod.app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as hc:
                        r = await hc.request(method, path, **kw)
                        r.raise_for_status()
                        return r.json()

                with mock.patch.object(main, "time", fake_time), \
                        mock.patch.object(main, "_now_local", lambda: BASE_NOW + timedelta(seconds=clk.t - 1000.0)), \
                        mock.patch.object(main, "_ui_lang", lambda *a: "ru"), \
                        mock.patch.object(main, "_splash_active", lambda: False), \
                        mock.patch.object(main.bridge, "status", new=mock.AsyncMock(return_value={"connected": True, "model": {"width": W, "height": H}})), \
                        mock.patch.object(main.bridge, "call", side_effect=real_embedded_call):
                    # Cycle 1 across all 5 events: each event is 1 combined GIF (5 GIF uploads total, 0 mid-event uploads!).
                    seen_cycle1 = []
                    for _ in range(1800):
                        await main._push_events()
                        if main._event_prefetch_task and not main._event_prefetch_task.done():
                            await main._event_prefetch_task
                        eid = extras.load_events().get("event_id")
                        if eid and (not seen_cycle1 or seen_cycle1[-1] != eid):
                            seen_cycle1.append(eid)
                            if len(seen_cycle1) == 6:  # wrapped back to event 0 (start of Cycle 2!)
                                break
                        clk.t += 0.1
                    self.assertEqual(len(seen_cycle1), 6)
                    self.assertEqual(seen_cycle1[0], seen_cycle1[5])
                    dyn_uploads_after_start_of_c2 = [u for u in self.sim.uploads if u[0].startswith("dyn")]
                    self.assertEqual(len(dyn_uploads_after_start_of_c2), 5, "only 5 GIF uploads for 5 events!")

                    uploads_snapshot = len(self.sim.uploads)
                    # Run full Cycle 2 across all 5 events -> ZERO new SEND_FILE uploads (neither dyn nor prime img)!
                    seen_cycle2 = [seen_cycle1[-1]]
                    for _ in range(1800):
                        await main._push_events()
                        if main._event_prefetch_task and not main._event_prefetch_task.done():
                            await main._event_prefetch_task
                        eid = extras.load_events().get("event_id")
                        if eid and seen_cycle2[-1] != eid:
                            seen_cycle2.append(eid)
                            if len(seen_cycle2) == 6:
                                break
                        clk.t += 0.1
                    self.assertEqual(len(seen_cycle2), 6)
                    self.assertEqual(
                        len(self.sim.uploads), uploads_snapshot,
                        "Cycle 2 must perform ZERO CMD_SEND_FILE flash writes!",
                    )
                    self.assertEqual(self.sim.ignored_same_mode_gif, 0, "Every GIF->GIF cached switch must prime SHOW_IMG!")
            finally:
                main._reset_event_prefetch_cache()
                extras.DATA_DIR, extras.EVENTS_FILE = old_data, old_ev

    async def test_five_step_playlist_caches_slots_and_disconnect_resets_cache(self):
        # 5 distinct mode media payloads (Clock PNG + Weather GIF + Eco GIF + Astro GIF + Event GIF)
        png_clock = extras._encode_png(extras.render_event_title_frame(EV_SUMMER, {"font": "pixel", "color": "00ff88"}))
        fc = {
            "current": {"temp": -3, "code": 71, "icon": "snow", "is_day": True, "wind": 4.0, "condition": "Снег"},
            "today": {"max": -1, "min": -6, "code": 71, "icon": "snow", "precip_mm": 0.0},
        }
        gif_weather = weather.build_media(fc, 6.0)["gif"]
        eco_sum = {
            "city": {"name": "Москва"}, "eaqi": 22, "pm25": 5.1, "pm10": 9.0,
            "uv": 1.2, "kp": 2.3, "cat": "good", "label": "Хорошо",
        }
        gif_eco = eco.build_media_from_summary(eco_sum)["gif"]
        gif_astro = astro.build_media({"name": "Москва", "lat": 55.75, "lon": 37.61}, "Europe/Moscow", BASE_NOW, "ru", 6.0)["gif"]
        gif_event = extras.build_event_full_days_media(EV_XMAS_BANG, {"font": "pixel", "color": "ffb020", "duration": 6}, 4, False, "ru")["gif"]

        async def play_round():
            await bmod.image(file=UploadFile(file=io.BytesIO(png_clock), filename="clock.png", headers=Headers({})), fit="stretch")
            for fn, g in (("weather.gif", gif_weather), ("eco.gif", gif_eco), ("astro.gif", gif_astro), ("event.gif", gif_event)):
                await bmod.gif(file=UploadFile(file=io.BytesIO(g), filename=fn, headers=Headers({})), speed=600, raw=True)

        await play_round()
        uploads_round1 = len(self.sim.uploads)
        self.assertGreaterEqual(uploads_round1, 8)  # 1 clock png + 4 gifs + 3 primes

        # Round 2 & Round 3: ZERO flash writes (0 CMD_SEND_FILE)!
        await play_round()
        await play_round()
        self.assertEqual(len(self.sim.uploads), uploads_round1, "Playlist rounds 2 & 3 must do 0 flash uploads!")
        self.assertEqual(self.sim.ignored_same_mode_gif, 0)

        # Disconnect resets the slot cache so a power-cycled panel gets fresh uploads on reconnect.
        bmod.panel.pj = None
        await bmod.panel._close()
        bmod.panel.pj = self.sim
        await play_round()
        self.assertGreater(len(self.sim.uploads), uploads_round1)


class GatewayFastAndLegacyFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old_pj, self.old_found, self.old_lock = bmod.panel.pj, bmod.panel.found, bmod.panel.lock
        bmod.panel.lock = asyncio.Lock()
        bmod._reset_slot_state()

    async def asyncTearDown(self):
        bmod.panel.pj, bmod.panel.found, bmod.panel.lock = self.old_pj, self.old_found, self.old_lock
        bmod._reset_slot_state()

    async def test_gateway_v290_binary_show_media_show_cached_and_psram_l2_show_by_hash(self):
        class FakeConnV290:
            def __init__(self):
                self.info = {"fw": "2.9.0", "chip": "ESP32-S3", "fast_media": True, "uptime": 500}
                self.rpc_calls: list[tuple[str, dict]] = []
                self.binary_calls: list[tuple[str, int, dict]] = []
                self.psram_store: set[str] = set()

            async def call(self, op: str, timeout: float = 15.0, **params):
                self.rpc_calls.append((op, params))
                if op == "show_cached":
                    return {"ok": True, "primed": bool(params.get("prime_name")), "acked": True}
                if op == "show_by_hash":
                    if params.get("sha256") not in self.psram_store:
                        raise GatewayError("gif not in PSRAM cache", "cache-miss")
                    return {"ok": True, "l2_hit": True, "acked": True}
                return {"ok": True, "payload": base64.b64encode(b"\x01").decode("ascii")}

            async def _call_timed(self, op: str, timeout: float, **params):
                return await self.call(op, timeout=timeout, **params)

            async def post_binary(self, path: str, body: bytes, params=None, headers=None, timeout: float = 20.0):
                p_len = int((params or {}).get("prime_len") or 0)
                if p_len > 0:
                    self.psram_store.add(hashlib.sha256(body[:p_len]).hexdigest())
                self.psram_store.add(hashlib.sha256(body[p_len:]).hexdigest())
                self.binary_calls.append((path, len(body), dict(headers or {})))
                return {"ok": True, "fw": "2.9.0", "fast_media": True, "acked": True}

        conn = FakeConnV290()
        model = P.load_models()[0]
        gw = bmod.GatewayPanelClient(conn, model, 512)
        bmod.panel.pj = gw
        bmod.panel.found = bmod.FoundInfo(name="P0AE", address="a4:00:00:00:00:01", model=model)

        gifs = [
            extras.build_event_full_days_media(EV_SUMMER, {"font": "pixel", "color": "ffb020", "duration": 6}, d, False, "ru")["gif"]
            for d in range(10, 19)  # 9 distinct >3.5KB GIFs -> 9th evicts dyn000001 from L1 but stays in L2 PSRAM!
        ]
        # 1) Upload first 8 GIFs -> 8 single-request binary POST /panel/show_media calls, 0 chunked RPCs!
        for i in range(8):
            r = await bmod.gif(file=UploadFile(file=io.BytesIO(gifs[i]), filename="ev.gif", headers=Headers({})), speed=600, raw=True)
            self.assertFalse(r["cached"])
        self.assertEqual(len(conn.binary_calls), 8)
        self.assertFalse(any(op.startswith("upload_") for op, _ in conn.rpc_calls))

        # 2) Re-show GIF 1 (still in L1 panel flash!) -> 1 atomic `show_cached` RPC, 0 binary uploads!
        r_hit = await bmod.gif(file=UploadFile(file=io.BytesIO(gifs[1]), filename="ev.gif", headers=Headers({})), speed=600, raw=True)
        self.assertTrue(r_hit["cached"])
        self.assertEqual(conn.rpc_calls[-1][0], "show_cached")
        self.assertEqual(len(conn.binary_calls), 8)

        # 3) Show 9th GIF -> evicts least-recently-used GIF 0 from L1 (`dyn000001`), 9th binary upload.
        await bmod.gif(file=UploadFile(file=io.BytesIO(gifs[8]), filename="ev.gif", headers=Headers({})), speed=600, raw=True)
        self.assertEqual(len(conn.binary_calls), 9)

        # 4) Show evicted GIF 0 again -> L1 miss, but L2 PSRAM HIT via `show_by_hash` (0 Wi-Fi binary upload!).
        r_l2 = await bmod.gif(file=UploadFile(file=io.BytesIO(gifs[0]), filename="ev.gif", headers=Headers({})), speed=600, raw=True)
        self.assertTrue(r_l2.get("l2_hit"))
        self.assertEqual(conn.rpc_calls[-1][0], "show_by_hash")
        self.assertEqual(len(conn.binary_calls), 9)

    async def test_gateway_v263_legacy_fallback_still_caches_eight_slots_with_zero_reuploads(self):
        class FakeConnV263:
            def __init__(self):
                self.info = {"fw": "2.6.3", "chip": "ESP32-S3", "uptime": 1000}
                self.rpc_calls: list[str] = []

            async def call(self, op: str, timeout: float = 15.0, **params):
                self.rpc_calls.append(op)
                if op in ("show_cached", "show_by_hash"):
                    raise GatewayError("unknown op", "device")
                return {"ok": True, "payload": base64.b64encode(b"\x01").decode("ascii"), "shown_ack": True}

            async def _call_timed(self, op: str, timeout: float, **params):
                return await self.call(op, timeout=timeout, **params)

            async def post_binary(self, path: str, body: bytes, params=None, headers=None, timeout: float = 20.0):
                raise GatewayError("not found", "unsupported")

        conn = FakeConnV263()
        model = P.load_models()[0]
        gw = bmod.GatewayPanelClient(conn, model, 512)
        bmod.panel.pj = gw
        bmod.panel.found = bmod.FoundInfo(name="P0AE", address="a4:00:00:00:00:01", model=model)

        g1 = extras.build_event_full_days_media(EV_SUMMER, {"font": "pixel", "color": "ffb020", "duration": 6}, 129, False, "ru")["gif"]
        g2 = extras.build_event_full_days_media(EV_SEA, {"font": "pixel", "color": "ffb020", "duration": 6}, 146, False, "ru")["gif"]

        await bmod.gif(file=UploadFile(file=io.BytesIO(g1), filename="e1.gif", headers=Headers({})), speed=600, raw=True)
        await bmod.gif(file=UploadFile(file=io.BytesIO(g2), filename="e2.gif", headers=Headers({})), speed=600, raw=True)
        self.assertIn("upload_begin", conn.rpc_calls)

        # Second pass on legacy v2.6.3 gateway: 0 upload_begin/upload_chunk/upload_small, only send_cmd!
        conn.rpc_calls.clear()
        r1 = await bmod.gif(file=UploadFile(file=io.BytesIO(g1), filename="e1.gif", headers=Headers({})), speed=600, raw=True)
        self.assertTrue(r1["cached"])
        self.assertEqual(conn.rpc_calls, ["send_cmd", "send_cmd"])


class V018BugfixesAndFirmwareCatalogTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_preview_key_includes_sub_stage_and_static_screens_route_to_png(self):
        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp):
            # 1) Static 1-unique-frame media routes to /image (PNG) instead of /gif.
            one_frame = extras._encode_gif([extras.render_event_title_frame(EV_SUMMER, {"font": "pixel", "color": "ffb020"})], 100)
            routed = main._gif_event_media("days_gif", "event.gif", one_frame, screen_s=6.0)
            self.assertEqual(routed["path"], "/image")
            self.assertEqual(routed["mime"], "image/png")

            # Static preset routes to /image (preset.png), never /gif.
            clk = _FakeTime()
            fb = _Scenario(tmp, [EV_SUMMER], BASE_NOW, duration=6)
            async with fb as sc:
                await main._preset_apply_persistent("busy", {"animation": "static", "speed": 25, "font": "pixel"}, None)
                self.assertEqual(sc.bridge.displays[-1]["path"], "/image")
                self.assertEqual(sc.bridge.displays[-1]["name"], "preset.png")

                # 2) /api/panel/live key includes sub_stage for >=24h events and /api/panel/live/sprite returns multi-frame full event sprite.
                await main.events_show()
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    meta = (await client.get("/api/panel/live")).json()
                    self.assertTrue(meta["key"].startswith("events:days:"))
                    sp = await client.get("/api/panel/live/sprite")
                    self.assertEqual(sp.status_code, 200)
                    self.assertGreater(int(sp.headers["x-frames"]), 20)

                    # 3) Concurrent PUT /api/events and POST /api/events/show serialize under _events_lock cleanly.
                    r_put, r_show = await asyncio.gather(
                        client.put("/api/events", json={
                            "font": "pixel", "color": "ffb020", "duration": 7,
                            "countdown_lead_min": 15, "items": [EV_SUMMER, EV_SEA],
                        }),
                        client.post("/api/events/show"),
                    )
                    self.assertEqual(r_put.status_code, 200)
                    self.assertEqual(r_show.status_code, 200)
                    self.assertTrue(extras.load_events()["active"])

                    # 4) Version & WebFlash OTA endpoints expose kLed 0.19.1 and valid 0xE9 OTA binary.
                    ver = (await client.get("/api/version")).json()
                    self.assertEqual(ver["version"], "0.19.1")
                    cat = (await client.get("/api/gateway/webflash/catalog")).json()
                    self.assertEqual(cat["fw_version"], "2.9.0")
                    ota_resp = await client.get("/api/gateway/webflash/lilygo-t3s3-epaper/ota.bin")
                    self.assertEqual(ota_resp.status_code, 200)
                    self.assertEqual(ota_resp.content[0], 0xE9)
                    self.assertGreater(len(ota_resp.content), 500_000)


if __name__ == "__main__":
    unittest.main()

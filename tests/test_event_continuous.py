"""Regression tests for the Events continuous 90 s hardware GIF countdown window (countdown_lead_min)."""
from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import httpx

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
ROOT = TESTS_DIR.parent

from test_event_transitions import (  # noqa: E402
    CFG, NY, XMAS, _Scenario, _base_frames_delays, _dominant_nonblack, _gif_frames, _same,
)
from app import extras, main  # noqa: E402

_FRAME_MAPS: dict[tuple, dict[bytes, int]] = {}


def _gif_countdown_values(raw_gif: bytes, ev: dict, cfg: dict = CFG, max_val: int = 800) -> list[int]:
    """Decode a local hardware countdown GIF into its exact sequence of HH:MM:SS integer seconds."""
    key = (ev.get("id"), ev.get("icon"), ev.get("color"), cfg.get("color"), cfg.get("font"), max_val)
    fmap = _FRAME_MAPS.get(key)
    if fmap is None:
        fmap = {
            extras.render_event_countdown_frame(ev, cfg, v).tobytes(): v
            for v in range(0, max_val + 1)
        }
        _FRAME_MAPS[key] = fmap
    base_frames, base_delays, tail = _base_frames_delays(raw_gif)
    if tail and tail > extras.EVENT_LIVE_HOLD_MS:
        raise AssertionError(f"hold tail too long: {tail}")
    if len(base_delays) > 1 and any(d != 1000 for d in base_delays[1:]):
        raise AssertionError(f"hardware countdown frames 1..N-1 must tick at 1000 ms: {base_delays[:6]}")
    vals = []
    for fr in base_frames:
        v = fmap.get(fr.tobytes())
        if v is None:
            raise AssertionError("countdown GIF contains an unexpected frame")
        vals.append(v)
    return vals


async def _drive(sc: _Scenario, until_clock: float, dt: float = 0.05) -> None:
    while sc.clock.t < until_clock:
        await main._push_events()
        await sc.settle()
        sc._record(extras.load_events())
        sc.clock.t += dt


class ContinuousSettingsTest(unittest.IsolatedAsyncioTestCase):
    def test_normalize_migration_and_validation(self):
        self.assertEqual(extras.normalize_event_countdown_lead_min(None), 10)
        self.assertEqual(extras.normalize_event_countdown_lead_min(""), 10)
        self.assertEqual(extras.normalize_event_countdown_lead_min(True), 10)
        self.assertEqual(extras.normalize_event_countdown_lead_min("bad"), 10)
        self.assertEqual(extras.normalize_event_countdown_lead_min(-5), 0)
        self.assertEqual(extras.normalize_event_countdown_lead_min(0), 0)
        self.assertEqual(extras.normalize_event_countdown_lead_min(1), 1)
        self.assertEqual(extras.normalize_event_countdown_lead_min(120), 120)
        self.assertEqual(extras.normalize_event_countdown_lead_min(999), 120)
        self.assertEqual(extras.normalize_event_countdown_lead_min("15.6"), 16)

        with tempfile.TemporaryDirectory() as tmp:
            old_data_dir, old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            try:
                extras.EVENTS_FILE.write_text(json.dumps({
                    "active": False, "font": "pixel", "color": "ffb020",
                    "duration": 8, "items": [NY],
                }), encoding="utf-8")
                self.assertEqual(extras.load_events()["countdown_lead_min"], 10)
                extras.save_events({"active": False, "font": "pixel", "color": "ffb020",
                                    "duration": 8, "countdown_lead_min": 0, "items": [NY]})
                self.assertEqual(extras.load_events()["countdown_lead_min"], 0)
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file

    async def test_api_state_validation_preview_and_markup(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)  # New Year in 5 min
        short_ev = {
            "id": "eu", "name": "Отпуск", "date": "2027-01-01", "time": "00:00",
            "icon": "case", "color": "", "yearly": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            old_data_dir, old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            try:
                with mock.patch.object(main, "_now_local", lambda: base_now):
                    transport = httpx.ASGITransport(app=main.app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        r = await client.get("/api/events")
                        self.assertEqual(r.status_code, 200)
                        self.assertEqual(r.json()["state"]["countdown_lead_min"], 10)

                        for raw, expected in ((0, 0), (-5, 0), (1, 1), (5, 5), (120, 120),
                                              (121, 120), ("bad", 10), (None, 10)):
                            r = await client.put("/api/events", json={
                                "countdown_lead_min": raw, "items": [short_ev],
                            })
                            self.assertEqual(r.status_code, 200)
                            self.assertEqual(r.json()["state"]["countdown_lead_min"], expected)

                        await client.put("/api/events", json={
                            "font": "pixel", "color": "ffb020", "duration": 8,
                            "countdown_lead_min": 10, "items": [NY],
                        })
                        rp = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        self.assertEqual(rp.status_code, 200)
                        frames, delays = _gif_frames(rp.content)
                        self.assertTrue(_same(
                            frames[0],
                            extras.render_event_countdown_frame(NY, CFG, 300),
                        ))
                        self.assertEqual(delays, [1000] * 8)

                        await client.put("/api/events", json={
                            "countdown_lead_min": 0, "items": [NY],
                        })
                        ro = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        frames_off, _ = _gif_frames(ro.content)
                        self.assertIsNone(frames_off[0].getbbox())
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file

    async def test_saved_setting_applies_to_active_events_immediately(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, duration=5, countdown_lead_min=0) as sc:
                await _drive(sc, sc.clock.t + 1.0)
                self.assertEqual(extras.load_events().get("sub_stage"), "title")

                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    r = await client.put("/api/events", json={
                        "font": "pixel", "color": "ffb020", "duration": 5,
                        "countdown_lead_min": 10, "items": [NY],
                    })
                    self.assertEqual(r.status_code, 200)
                with sc.allow_override():
                    await _drive(sc, sc.clock.t + 1.0)
                self.assertEqual(extras.load_events().get("sub_stage"), "cont")
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertEqual(len(conts), 1)
                vals = _gif_countdown_values(conts[0]["data"], NY)
                self.assertEqual(vals[0], int(math.ceil(1300.0 - conts[0]["frame0_at"])))
                self.assertEqual(sc.bridge.stage_calls, [])


class ContinuousCountdownFlowTest(unittest.IsolatedAsyncioTestCase):
    BASE_NOW = datetime(2025, 12, 31, 23, 55, 0)  # 300 s before New Year

    async def test_lead10_five_minutes_uses_12s_single_rpc_gifs_to_fireworks_with_zero_ble_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], self.BASE_NOW,
                duration=5, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 300.0
                await _drive(sc, target + 30.0)
                states = [h["state"] for h in sc.history]
                self.assertEqual(states[0], (0, "cont"))
                for forbidden in ((0, "title"), (0, "count"), (0, "days")):
                    self.assertNotIn(forbidden, states)
                self.assertIn((0, "celebrate"), states)

                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                # 300 s / 12 s = 25 single-RPC (<=3.5 KB) hardware GIF uploads across 5 minutes
                self.assertEqual(len(conts), 25)
                all_vals: list[int] = []
                for d in conts:
                    self.assertLessEqual(len(d["data"]), 3500, "every cont_gif must fit single-RPC <=3500 B")
                    self.assertTrue(d["primed"], "every cont_gif must prime frame 0 via SHOW_IMG")
                    vals = _gif_countdown_values(d["data"], NY)
                    self.assertNotIn(0, vals, "00:00:00 frame must never be shown")
                    all_vals.extend(vals)
                self.assertEqual(all_vals, list(range(300, 0, -1)),
                                 "seconds must count 05:00 -> 00:01 without gaps or duplicates")

                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                after_cel = [u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6]
                self.assertEqual(after_cel, [], "0 BLE requests allowed after fireworks start!")
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_cold_start_85s_before_midnight_hits_00_00_00_within_250ms_including_fractional_prime(self):
        # 1) Exact 23:58:35 cold start (85 s before 00:00:00): balanced 12,12,12,12,12,12,13 segments -> 00:00:00 +- 0.25 s.
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], datetime(2025, 12, 31, 23, 58, 35),
                duration=8, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 85.0
                await _drive(sc, target + 25.0)
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertEqual(len(conts), 7)
                seg_lens = [len(_gif_countdown_values(d["data"], NY)) for d in conts]
                self.assertEqual(seg_lens, [12, 12, 12, 12, 12, 12, 13])
                vals = [v for d in conts for v in _gif_countdown_values(d["data"], NY)]
                self.assertEqual(vals, list(range(85, 0, -1)))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual(sc.bridge.frozen_early, [])

        # 2) Fractional cold start at 23:58:35.700 (84.30 s left): prime_png shows 01:25 (85) while GIF frame 0 starts at 01:24 (84).
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], datetime(2025, 12, 31, 23, 58, 35, 700_000),
                duration=8, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 84.3
                await _drive(sc, target + 25.0)
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertTrue(conts[0]["prime_png"], "crossing integer boundary must supply custom prime_b64")
                import io as _io
                from PIL import Image as _Image
                prime_im = _Image.open(_io.BytesIO(conts[0]["prime_png"])).convert("RGB")
                self.assertTrue(_same(prime_im, extras.render_event_countdown_frame(NY, CFG, 85)))
                vals = [v for d in conts for v in _gif_countdown_values(d["data"], NY)]
                self.assertEqual(vals, list(range(84, 0, -1)))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_lead3_rotates_until_03_00_then_continuous_to_fireworks(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], self.BASE_NOW,
                duration=5, countdown_lead_min=3,
            ) as sc:
                target = sc.clock.t + 300.0
                threshold_clock = sc.clock.t + 120.0  # 03:00 left
                await _drive(sc, threshold_clock - 0.5)
                pre_states = [h["state"] for h in sc.history]
                self.assertIn((0, "title"), pre_states)
                self.assertIn((0, "count"), pre_states)
                self.assertNotIn((0, "cont"), pre_states)

                await _drive(sc, target + 25.0)
                cont_idx = next(i for i, h in enumerate(sc.history) if h["state"] == (0, "cont"))
                for h in sc.history[cont_idx:]:
                    if h["state"] == (0, "celebrate"):
                        break
                    self.assertEqual(h["state"], (0, "cont"))

                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                all_vals: list[int] = []
                for d in conts:
                    all_vals.extend(_gif_countdown_values(d["data"], NY))
                self.assertEqual(all_vals, list(range(all_vals[0], 0, -1)))
                self.assertEqual(all_vals[-1], 1)

                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_lead0_keeps_normal_rotation_up_to_final_60s_and_celebrates(self):
        base_now = datetime(2025, 12, 31, 23, 58, 45)  # 75 s before New Year
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY, XMAS], base_now,
                duration=5, countdown_lead_min=0,
            ) as sc:
                target = sc.clock.t + 75.0
                await _drive(sc, target + 20.0)
                states = [h["state"] for h in sc.history]
                self.assertIn((0, "title"), states)
                self.assertIn((0, "count"), states)
                self.assertNotIn((0, "cont"), states)
                self.assertIn((0, "celebrate"), states)
                cnts = [d for d in sc.bridge.displays if d["name"] == "event_count.gif"]
                self.assertTrue(cnts)
                for d in cnts:
                    self.assertNotIn(0, _gif_countdown_values(d["data"], NY))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_multiple_events_pick_nearest_in_window_and_keep_fireworks_uninterrupted(self):
        near = {
            "id": "near", "name": "Ближе", "date": "2025-12-31", "time": "23:58",
            "icon": "star", "color": "ff4040", "yearly": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY, near], self.BASE_NOW,
                duration=5, countdown_lead_min=10,
            ) as sc:
                target_near = sc.clock.t + 180.0
                await _drive(sc, target_near + 60.0)
                self.assertNotIn(1, {h["idx"] for h in sc.history})
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                vals: list[int] = []
                for d in conts:
                    vals.extend(_gif_countdown_values(d["data"], near))
                self.assertEqual(vals, list(range(180, 0, -1)))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target_near, delta=0.25)
                cel_frames, _ = _gif_frames(cels[0]["data"])
                red = _dominant_nonblack(cel_frames[-1])
                self.assertIsNotNone(red)
                self.assertGreater(red[0], red[2])
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])


if __name__ == "__main__":
    unittest.main()

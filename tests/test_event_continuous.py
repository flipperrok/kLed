"""Regression tests for the Events continuous 1 Hz PNG countdown window (countdown_lead_min)."""
from __future__ import annotations

import io
import json
import math
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
ROOT = TESTS_DIR.parent

from test_event_transitions import (  # noqa: E402
    CFG, NY, XMAS, _Scenario, _dominant_nonblack, _gif_frames, _same,
)
from app import extras, main  # noqa: E402

_PNG_MAPS: dict[tuple, dict[bytes, int]] = {}


def _png_value(raw_png: bytes, ev: dict, cfg: dict = CFG, max_val: int = 620) -> int:
    key = (ev.get("id"), ev.get("icon"), ev.get("color"), cfg.get("color"), cfg.get("font"), max_val)
    fmap = _PNG_MAPS.get(key)
    if fmap is None:
        fmap = {
            extras.render_event_countdown_frame(ev, cfg, v).tobytes(): v
            for v in range(0, max_val + 1)
        }
        _PNG_MAPS[key] = fmap
    im = Image.open(io.BytesIO(raw_png)).convert("RGB")
    val = fmap.get(im.tobytes())
    if val is None:
        raise AssertionError("countdown PNG does not match any expected HH:MM:SS frame")
    return val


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

        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('for="evCountLead">Непрерывный отсчёт, мин до события<', html)
        self.assertIn('id="evCountLead" min="0" max="120" value="10"', html)
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("countdown_lead_min: 10", js)
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('"Непрерывный отсчёт, мин до события": "Continuous countdown, min before event"', i18n)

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
                cds = [d for d in sc.bridge.displays if d["name"] == "event_cd.png"]
                self.assertTrue(cds)
                v0 = _png_value(cds[0]["data"], NY)
                self.assertEqual(v0, int(math.ceil(1300.0 - cds[0]["at"])))
                self.assertEqual(sc.bridge.stage_calls, [])


class ContinuousCountdownFlowTest(unittest.IsolatedAsyncioTestCase):
    BASE_NOW = datetime(2025, 12, 31, 23, 55, 0)  # 300 s before New Year

    async def test_lead10_five_minutes_is_continuous_1hz_png_to_fireworks_with_zero_ble_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], self.BASE_NOW, image_delay=0.2, gif_delay=0.2,
                duration=5, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 300.0
                await _drive(sc, target + 30.0)
                states = [h["state"] for h in sc.history]
                self.assertEqual(states[0], (0, "cont"), "must start directly with 1 Hz PNG countdown")
                for forbidden in ((0, "title"), (0, "count"), (0, "days")):
                    self.assertNotIn(forbidden, states)
                self.assertIn((0, "celebrate"), states)

                displays = sc.bridge.displays
                self.assertFalse(any(
                    d["name"] in ("event_title.gif", "event_cont.gif", "event_count.gif", "event.gif")
                    for d in displays
                ))
                cds = [d for d in displays if d["name"] == "event_cd.png"]
                vals = [_png_value(d["data"], NY) for d in cds]
                self.assertNotIn(0, vals, "00:00:00 frame must never be shown")
                self.assertEqual(vals, list(range(300, 0, -1)),
                                 "seconds must tick 05:00 -> 00:01 via 1 Hz PNGs without gaps or repeats")
                # Frame 0 starts at activation (t=1000.0, lands at 1000.2); frame 1 locks onto
                # the exact wall-clock second rollover (1001.0), and every tick after is 1.00 s.
                self.assertGreater(cds[1]["at"] - cds[0]["at"], 0.5)
                self.assertLessEqual(cds[1]["at"] - cds[0]["at"], 1.1)
                for prev, nxt in zip(cds[1:], cds[2:]):
                    gap = nxt["at"] - prev["at"]
                    self.assertAlmostEqual(gap, 1.0, delta=0.08)

                cels = [d for d in displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1, "fireworks GIF must be uploaded once at 00:00:00")
                self.assertAlmostEqual(cels[0]["at"], target, delta=0.20)
                after_cel = [u for u in sc.bridge.uploads if u["start"] > cels[0]["at"] + 1e-6]
                self.assertEqual(after_cel, [], "0 BLE requests allowed after fireworks start!")
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_lead3_rotates_until_03_00_then_continuous_to_fireworks(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], self.BASE_NOW, image_delay=0.2, gif_delay=0.35,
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
                cont_h = sc.history[cont_idx]
                self.assertAlmostEqual(cont_h["shown_at"], threshold_clock, delta=0.8)
                for h in sc.history[cont_idx:]:
                    if h["state"] == (0, "celebrate"):
                        break
                    self.assertEqual(h["state"], (0, "cont"))

                cont_pngs = [
                    d for d in sc.bridge.displays
                    if d["name"] == "event_cd.png" and d["at"] >= cont_h["shown_at"] - 1e-6
                ]
                vals = [_png_value(d["data"], NY) for d in cont_pngs]
                self.assertEqual(vals[0], 180, "continuous countdown must start at 00:03:00")
                self.assertEqual(vals, list(range(180, 0, -1)))

                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["at"], target, delta=0.20)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["at"] + 1e-6], [])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_lead0_keeps_normal_rotation_up_to_final_60s_and_celebrates(self):
        base_now = datetime(2025, 12, 31, 23, 58, 45)  # 75 s before New Year
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY, XMAS], base_now, image_delay=0.2, gif_delay=0.4,
                duration=5, countdown_lead_min=0,
            ) as sc:
                target = sc.clock.t + 75.0
                await _drive(sc, target + 20.0)
                states = [h["state"] for h in sc.history]
                self.assertIn((0, "title"), states)
                self.assertIn((0, "count"), states)
                self.assertNotIn((0, "cont"), states)
                self.assertIn((0, "celebrate"), states)
                # Final 60 s climax pins rotation to event 0 (NY), never rotating to XMAS right before 00:00:00.
                late_states = [h["state"] for h in sc.history if h["shown_at"] > sc.clock.t - 50.0]
                self.assertFalse(any(idx == 1 for idx, _sub in late_states))
                cds = [d for d in sc.bridge.displays if d["name"] == "event_cd.png"]
                self.assertTrue(all(_png_value(d["data"], NY) >= 1 for d in cds))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["at"] + 1e-6], [])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_multiple_events_pick_nearest_in_window_and_keep_fireworks_uninterrupted(self):
        near = {
            "id": "near", "name": "Ближе", "date": "2025-12-31", "time": "23:58",
            "icon": "star", "color": "ff4040", "yearly": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY, near], self.BASE_NOW, image_delay=0.2, gif_delay=0.3,
                duration=5, countdown_lead_min=10,
            ) as sc:
                target_near = sc.clock.t + 180.0  # 23:58:00, 3 min away
                # Drive through 00:00:00 AND 60 s into fireworks climax!
                await _drive(sc, target_near + 60.0)
                states = [h["state"] for h in sc.history]
                self.assertIn((0, "cont"), states)
                self.assertIn((0, "celebrate"), states)
                self.assertNotIn(1, {h["idx"] for h in sc.history})
                cds = [d for d in sc.bridge.displays if d["name"] == "event_cd.png"]
                vals = [_png_value(d["data"], near) for d in cds]
                self.assertEqual(vals, list(range(180, 0, -1)))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                cel_frames, _ = _gif_frames(cels[0]["data"])
                red = _dominant_nonblack(cel_frames[-1])
                self.assertIsNotNone(red)
                self.assertGreater(red[0], red[2])
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["at"] + 1e-6], [],
                                 "another event in window must NOT interrupt the 3-minute fireworks climax")
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])


if __name__ == "__main__":
    unittest.main()

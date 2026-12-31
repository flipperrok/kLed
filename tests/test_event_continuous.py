"""Regression tests for the Events continuous countdown window (countdown_lead_min)."""
from __future__ import annotations

import asyncio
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
    CFG, NY, XMAS, _Scenario, _base_frames_delays, _gif_frames, _same,
)
from app import extras, main  # noqa: E402


def _countdown_values(raw: bytes, ev: dict, cfg: dict = CFG, max_val: int = 400):
    """Decode one local countdown GIF into its logical HH:MM:SS values."""
    base_frames, base_delays, tail = _base_frames_delays(raw)
    if tail and tail > extras.EVENT_LIVE_HOLD_MS:
        raise AssertionError(f"hold tail too long: {tail}")
    if any(d != 1000 for d in base_delays):
        raise AssertionError(f"countdown frames must tick at 1000 ms: {base_delays[:8]}")
    fmap = {extras.render_event_countdown_frame(ev, cfg, v).tobytes(): v
            for v in range(1, max_val + 1)}
    vals = [fmap.get(fr.tobytes()) for fr in base_frames]
    if any(v is None for v in vals):
        raise AssertionError("countdown GIF contains an unexpected frame")
    return vals, tail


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
                # Legacy events.json without countdown_lead_min migrates to the 10 min default.
                extras.EVENTS_FILE.write_text(json.dumps({
                    "active": False, "font": "pixel", "color": "ffb020",
                    "duration": 8, "items": [NY],
                }), encoding="utf-8")
                self.assertEqual(extras.load_events()["countdown_lead_min"], 10)
                # Explicit 0 stays disabled (falsy value must not be replaced by the default).
                extras.save_events({"active": False, "font": "pixel", "color": "ffb020",
                                    "duration": 8, "countdown_lead_min": 0, "items": [NY]})
                self.assertEqual(extras.load_events()["countdown_lead_min"], 0)
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file

    async def test_api_state_validation_preview_and_markup(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)  # New Year in exactly 5 min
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

                        r = await client.put("/api/events", json={
                            "font": "pixel", "color": "ffb020", "duration": 8,
                            "countdown_lead_min": 5, "items": [short_ev],
                        })
                        self.assertEqual(r.status_code, 200)
                        self.assertEqual(r.json()["state"]["countdown_lead_min"], 5)
                        self.assertEqual(extras.load_events()["countdown_lead_min"], 5)
                        r = await client.get("/api/events")
                        self.assertEqual(r.json()["state"]["countdown_lead_min"], 5)

                        for raw, expected in ((0, 0), (-5, 0), (1, 1), (120, 120),
                                              (121, 120), ("bad", 10), (None, 10)):
                            r = await client.put("/api/events", json={
                                "countdown_lead_min": raw, "items": [short_ev],
                            })
                            self.assertEqual(r.status_code, 200)
                            self.assertEqual(r.json()["state"]["countdown_lead_min"], expected)
                        r = await client.put("/api/events", json={
                            "font": "pixel", "color": "ffb020", "duration": 8,
                            "countdown_lead_min": 10, "items": [NY],
                        })
                        self.assertEqual(r.status_code, 200)
                        self.assertEqual(r.json()["state"]["countdown_lead_min"], 10)

                        # Continuous window preview starts directly with the countdown
                        # (no title screen) and ticks local 1 s frames.
                        rp = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        self.assertEqual(rp.status_code, 200)
                        self.assertEqual(rp.headers["content-type"], "image/gif")
                        frames, delays = _gif_frames(rp.content)
                        val0 = 300  # 5 min to 2026-01-01 00:00
                        self.assertTrue(_same(
                            frames[0],
                            extras.render_event_countdown_frame(NY, CFG, val0),
                        ), "continuous preview must start with HH:MM:SS, not the title")
                        self.assertEqual(delays, [1000] * 8)

                        # Turning continuous mode off returns the legacy title-first preview.
                        await client.put("/api/events", json={
                            "countdown_lead_min": 0, "items": [NY],
                        })
                        ro = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        frames_off, _delays_off = _gif_frames(ro.content)
                        self.assertIsNone(frames_off[0].getbbox(),
                                          "with countdown_lead_min=0 preview keeps the title first")
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file

        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('for="evCountLead">Непрерывный отсчёт, мин до события<', html)
        self.assertIn('id="evCountLead" min="0" max="120" value="10"', html)
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("countdown_lead_min: 10", js)
        self.assertIn("evLeadMin(EV_UI.countdown_lead_min)", js)
        self.assertIn("$('evCountLead').addEventListener('change'", js)
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('"Непрерывный отсчёт, мин до события": "Continuous countdown, min before event"', i18n)
        self.assertIn("Continuous countdown, min before event", i18n)
        en = (ROOT / "README.md").read_text(encoding="utf-8")
        ru = (ROOT / "README.ru.md").read_text(encoding="utf-8")
        self.assertIn("countdown_lead_min", en)
        self.assertIn("Continuous countdown, min before event", en)
        self.assertIn("Непрерывный отсчёт, мин до события", ru)
        self.assertIn("countdown_lead_min", ru)

    async def test_saved_setting_applies_to_active_events_immediately(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, duration=5,
                                 countdown_lead_min=0) as sc:
                # Off: normal rotation starts with the title.
                await _drive(sc, sc.clock.t + 1.0)
                st = extras.load_events()
                self.assertEqual(st.get("sub_stage"), "title")
                self.assertEqual(extras.load_events()["countdown_lead_min"], 0)

                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    r = await client.put("/api/events", json={
                        "font": "pixel", "color": "ffb020", "duration": 5,
                        "countdown_lead_min": 10, "items": [NY],
                    })
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["state"]["countdown_lead_min"], 10)
                    self.assertTrue(r.json()["state"]["active"])
                # The very next tick switches to continuous countdown without waiting
                # for the old title screen interval to finish.
                await _drive(sc, sc.clock.t + 1.0)
                st = extras.load_events()
                self.assertEqual(st.get("sub_stage"), "cont")
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertTrue(conts)
                vals, _tail = _countdown_values(conts[0]["data"], NY)
                # The countdown starts at the actual current ceil(seconds_left), not the
                # stale pre-save value; the target stays at clock 1000 + 300 s.
                self.assertEqual(vals[0], int(math.ceil(1300.0 - conts[0]["at"])))
                self.assertTrue(290 <= vals[0] <= 300)


class ContinuousCountdownFlowTest(unittest.IsolatedAsyncioTestCase):
    BASE_NOW = datetime(2025, 12, 31, 23, 55, 0)  # 300 s before New Year

    async def test_lead10_five_minutes_is_continuous_from_05_00_to_fireworks(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], self.BASE_NOW, image_delay=0.2, gif_delay=0.2,
                                 duration=5, countdown_lead_min=10) as sc:
                target = sc.clock.t + 300.0
                await _drive(sc, target + 0.3)
                states = [h["state"] for h in sc.history]
                self.assertEqual(states[0], (0, "cont"), "must start directly with countdown")
                for forbidden in ((0, "title"), (0, "count"), (0, "days")):
                    self.assertNotIn(forbidden, states)
                self.assertIn((0, "celebrate"), states)
                displays = sc.bridge.displays
                self.assertFalse(any(d["name"] in ("event_title.gif", "event_count.gif", "event.gif")
                                     for d in displays))
                conts = [d for d in displays if d["name"] == "event_cont.gif"]
                self.assertEqual(len(conts), 5, "300 s must be split into five 60 s GIF segments")
                zero = extras.render_event_countdown_frame(NY, CFG, 0)
                all_vals = []
                for d in conts:
                    self.assertLessEqual(len(d["data"]), 25500, "each segment must fit the panel slot")
                    frames, _delays = _gif_frames(d["data"])
                    self.assertFalse(any(_same(fr, zero) for fr in frames),
                                     "continuous countdown must never contain 00:00:00")
                    vals, _tail = _countdown_values(d["data"], NY)
                    all_vals.extend(vals)
                    self.assertLessEqual(len(vals), extras.EVENT_CONT_SEGMENT_S)
                self.assertEqual(all_vals, list(range(300, 0, -1)),
                                 "seconds must count 05:00 → 00:01 without gaps or repeats")
                # Segment joins have no visible pause (>0.15 s).
                for prev, nxt in zip(conts, conts[1:]):
                    gap = nxt["at"] - prev["at"]
                    self.assertLessEqual(abs(gap - 60.0), 0.15,
                                         f"pause/jump at segment join: {gap:.3f}s")
                celebrate = next(d for d in displays if d["name"] == "event_cel.gif")
                self.assertAlmostEqual(celebrate["at"], target, delta=0.16,
                                       msg="fireworks must start at 00:00:00")
                self.assertLessEqual(celebrate["uploaded_end"], celebrate["show_start"] + 1e-6,
                                     "fireworks must be staged before target")

    async def test_lead5_at_five_minutes_also_starts_continuous(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], self.BASE_NOW, duration=5,
                                 countdown_lead_min=5) as sc:
                await _drive(sc, sc.clock.t + 1.0)
                st = extras.load_events()
                self.assertEqual(st.get("sub_stage"), "cont")
                self.assertEqual(extras.load_events()["countdown_lead_min"], 5)
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertTrue(conts)
                vals, _tail = _countdown_values(conts[0]["data"], NY)
                self.assertEqual(vals[0], 300)
                self.assertEqual([h["state"] for h in sc.history][0], (0, "cont"))

    async def test_lead0_disables_continuous_and_keeps_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], self.BASE_NOW, duration=5,
                                 countdown_lead_min=0) as sc:
                await _drive(sc, sc.clock.t + 9.0)
                states = [h["state"] for h in sc.history]
                self.assertIn((0, "title"), states)
                self.assertIn((0, "count"), states)
                self.assertNotIn((0, "cont"), states)
                self.assertFalse(any(d["name"] == "event_cont.gif" for d in sc.bridge.displays))
                self.assertTrue(any(d["name"] == "event_title.gif" for d in sc.bridge.displays))
                self.assertTrue(any(d["name"] == "event_count.gif" for d in sc.bridge.displays))

    async def test_lead3_rotates_until_three_minutes_then_continuous(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], self.BASE_NOW, duration=5,
                                 countdown_lead_min=3) as sc:
                target = sc.clock.t + 300.0
                threshold_clock = sc.clock.t + 120.0  # 300 s − 3 min
                # Normal rotation is visible before the 3-minute window.
                await _drive(sc, threshold_clock - 0.5)
                pre_states = [h["state"] for h in sc.history]
                self.assertIn((0, "title"), pre_states)
                self.assertIn((0, "count"), pre_states)
                self.assertNotIn((0, "cont"), pre_states)
                # Then continuous countdown runs through 00:00:00 -> fireworks.
                await _drive(sc, target + 0.3)
                states = [h["state"] for h in sc.history]
                cont_idx = next(i for i, h in enumerate(sc.history) if h["state"] == (0, "cont"))
                cont_h = sc.history[cont_idx]
                self.assertAlmostEqual(cont_h["shown_at"], threshold_clock, delta=0.8,
                                       msg="continuous countdown must start at the 3-minute threshold")
                for h in sc.history[cont_idx:]:
                    if h["state"] == (0, "celebrate"):
                        break
                    self.assertEqual(h["state"], (0, "cont"),
                                     "no title/count/days rotation after continuous starts")
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertGreaterEqual(len(conts), 3)
                all_vals = []
                for d in conts:
                    vals, _tail = _countdown_values(d["data"], NY)
                    all_vals.extend(vals)
                self.assertEqual(all_vals, list(range(all_vals[0], 0, -1)),
                                 "no skipped/repeated seconds after threshold")
                self.assertEqual(all_vals[0], 180, "countdown starts from 00:03:00")
                celebrate = next(d for d in sc.bridge.displays if d["name"] == "event_cel.gif")
                self.assertAlmostEqual(celebrate["at"], target, delta=0.16)
                self.assertLessEqual(celebrate["uploaded_end"], celebrate["show_start"] + 1e-6)
                self.assertIn((0, "celebrate"), [h["state"] for h in sc.history])

    async def test_multiple_events_pick_nearest_in_window_only(self):
        near = {
            "id": "near", "name": "Ближе", "date": "2025-12-31", "time": "23:58",
            "icon": "star", "color": "ff4040", "yearly": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY, near], self.BASE_NOW, duration=5,
                                 countdown_lead_min=10) as sc:
                target_near = sc.clock.t + 180.0  # 23:58:00, 3 min away
                await _drive(sc, target_near + 0.5)
                states = [h["state"] for h in sc.history]
                self.assertIn((0, "cont"), states)
                self.assertIn((0, "celebrate"), states)
                self.assertNotIn(1, {h["idx"] for h in sc.history},
                                 "the farther event must not be shown while nearest counts down")
                self.assertFalse(any(d["name"] in ("event_title.gif", "event_count.gif", "event.gif")
                                     for d in sc.bridge.displays),
                                 "continuous countdown must not rotate to titles/days of any event")
                conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                self.assertTrue(conts)
                all_vals = []
                for d in conts:
                    vals, _tail = _countdown_values(d["data"], near)
                    all_vals.extend(vals)
                self.assertEqual(all_vals, list(range(180, 0, -1)),
                                 "nearest event must count from 03:00 to 00:01")
                cel = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertTrue(cel)
                cel_frames, _ = _gif_frames(cel[0]["data"])
                red = _dominant_nonblack(cel_frames[-1])
                self.assertIsNotNone(red)
                self.assertGreater(red[0], red[2], "fireworks must belong to the nearest red event")
                self.assertAlmostEqual(cel[0]["at"], target_near, delta=0.16)

    async def test_segment_joins_with_slow_ble_delays_stay_seamless(self):
        for image_delay, gif_delay, show_delay in ((0.2, 0.5, 0.05),
                                                   (0.2, 2.0, 0.15)):
            with self.subTest(image_delay=image_delay, gif_delay=gif_delay, show_delay=show_delay):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, [NY], self.BASE_NOW,
                                         image_delay=image_delay, gif_delay=gif_delay,
                                         show_delay=show_delay, duration=5,
                                         countdown_lead_min=3) as sc:
                        target = sc.clock.t + 300.0
                        await _drive(sc, target + 0.3)
                        conts = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                        self.assertGreaterEqual(len(conts), 3)
                        zero = extras.render_event_countdown_frame(NY, CFG, 0)
                        all_vals = []
                        for d in conts:
                            self.assertLessEqual(len(d["data"]), 25500)
                            frames, _delays = _gif_frames(d["data"])
                            self.assertFalse(any(_same(fr, zero) for fr in frames))
                            vals, _tail = _countdown_values(d["data"], NY)
                            all_vals.extend(vals)
                        self.assertTrue(all_vals)
                        self.assertEqual(all_vals, list(range(all_vals[0], 0, -1)),
                                         "segment chain must not skip or repeat seconds")
                        self.assertEqual(all_vals[-1], 1)
                        # Every continuation segment was staged before its /show and none
                        # of them waited for an upload at the boundary.
                        for d in conts[1:]:
                            self.assertEqual(d["source"], "staged")
                            self.assertLessEqual(d["uploaded_end"], d["show_start"] + 1e-6,
                                                 "next segment was not preloaded before its boundary")
                        # Segment-to-segment display gap stays within 0.15 s.
                        for prev, nxt in zip(conts, conts[1:]):
                            gap = nxt["at"] - prev["at"]
                            self.assertLessEqual(gap, 60.15, f"pause at join: {gap:.3f}s")
                            self.assertGreaterEqual(gap, 59.85, f"jump at join: {gap:.3f}s")
                        celebrate = next(d for d in sc.bridge.displays if d["name"] == "event_cel.gif")
                        self.assertAlmostEqual(celebrate["at"], target, delta=0.16)
                        self.assertLessEqual(celebrate["uploaded_end"], celebrate["show_start"] + 1e-6,
                                             "fireworks must be preloaded before 00:00:00")


def _dominant_nonblack(im: Image.Image):
    colors = im.getcolors(extras.W * extras.H) or []
    colors = [(cnt, col) for cnt, col in colors if col != (0, 0, 0)]
    return max(colors)[1] if colors else None


if __name__ == "__main__":
    unittest.main()

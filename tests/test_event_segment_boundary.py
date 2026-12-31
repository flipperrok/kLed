"""Hardware regression tests for AC6951C + ESP32 gateway v2.8.2:
- Owner 12-minute 'тестовый' repro (11:59 -> 10:59 -> 00:00:00) at countdown_lead_min=10 and 15
- Owner 10-minute 09:54 -> 08:54 -> 05:54 -> 00:00:00 fireworks repro
- Real bridge/bridge.py + strict AC6951C hardware simulator (both flash-upload freeze AND GIF->GIF ignored SHOW_GIF laws)"""
from __future__ import annotations

import asyncio
import base64
import io
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_event_transitions import (  # noqa: E402
    CFG, NY, XMAS, W, H, _FakeBridge, _FakeTime, _Scenario,
    _assert_ac6951c_gce_delays_safe, _base_frames_delays, _gif_frames,
)
from test_event_continuous import _gif_countdown_values  # noqa: E402
from app import bridge as app_bridge, extras, main  # noqa: E402

TESTOVY = {
    "id": "ev_test",
    "name": "тестовый",
    "date": "2026-01-01",
    "time": "00:00",
    "icon": "gift",
    "color": "ffb020",
    "yearly": False,
}


async def _drive(sc: _Scenario, until_clock: float, dt: float = 0.05) -> None:
    while sc.clock.t < until_clock:
        await main._push_events()
        await sc.settle()
        sc._record(extras.load_events())
        sc.clock.t += dt


class AC6951CHardwareReproTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner_12min_testovy_repro_lead10_rotates_past_11_59_and_10_59_into_continuous_and_fireworks(self):
        """Exact v0.17.15 owner repro #1: single event 'тестовый' (65 px scrolling title) starting
        at 12:05 remaining with default countdown_lead_min=10 and duration=5.
        Must rotate title_gif <-> 5s hardware count_gif smoothly across 11:59 and 10:59 without
        hanging, switch at <=10:00 into 90s continuous segments, and launch uninterrupted fireworks at 00:00:00."""
        base_now = datetime(2025, 12, 31, 23, 47, 55)  # 725 s (12:05) before 00:00:00
        cfg5 = dict(CFG, duration=5)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [TESTOVY], base_now,
                duration=5, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 725.0
                await _drive(sc, target + 185.0)

                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

                states = [h["state"] for h in sc.history]
                # Outside 10 min (12:05 -> 10:00): rotates title <-> count, never stuck on count!
                self.assertIn((0, "title"), states)
                self.assertIn((0, "count"), states)
                self.assertIn((0, "cont"), states)
                self.assertIn((0, "celebrate"), states)

                count_gifs = [d for d in sc.bridge.displays if d["name"] == "event_count.gif"]
                self.assertGreaterEqual(len(count_gifs), 8, "must rotate multiple times between 12:05 and 10:00")
                for cg in count_gifs:
                    self.assertTrue(cg["primed"], "title_gif -> count_gif must prime via SHOW_IMG")

                cont_gifs = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                cont_vals: list[int] = []
                for cg in cont_gifs:
                    self.assertLessEqual(len(cg["data"]), 3500)
                    self.assertTrue(cg["primed"], "every cont_gif transition must prime via SHOW_IMG")
                    cont_vals.extend(_gif_countdown_values(cg["data"], TESTOVY, cfg5, max_val=750))
                self.assertEqual(cont_vals, list(range(cont_vals[0], 0, -1)),
                                 "continuous window must tick contiguously down to 00:00:01")
                self.assertEqual(cont_vals[-1], 1)

                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])

    async def test_owner_12min_testovy_repro_lead15_continuous_across_11_59_and_10_59_to_fireworks(self):
        """Exact v0.17.15 owner repro #2: single event 'тестовый' at 12:05 remaining with
        countdown_lead_min=15 under honest byte-proportional BLE physics (`0.12 + bytes/9000` + `+0.10 s` SHOW_GIF).
        Must run balanced 12 s single-RPC crystal GIF segments continuously across 11:59 (719)
        and 10:59 (659) down to 00:01 -> 00:00:00 fireworks without a single skipped/repeated second."""
        base_now = datetime(2025, 12, 31, 23, 47, 55)  # 725 s (12:05) before 00:00:00
        cfg5 = dict(CFG, duration=5)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [TESTOVY], base_now,
                duration=5, countdown_lead_min=15,
            ) as sc:
                target = sc.clock.t + 725.0
                await _drive(sc, target + 185.0)

                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])
                cont_gifs = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                # 725 s = 59 * 12 s + 9 s + 8 s = 61 balanced single-RPC uploads (no 5 s runt tail!)
                self.assertEqual(len(cont_gifs), 61)
                vals: list[int] = []
                for cg in cont_gifs:
                    self.assertLessEqual(len(cg["data"]), 3500)
                    vals.extend(_gif_countdown_values(cg["data"], TESTOVY, cfg5, max_val=750))
                self.assertIn(719, vals, "must pass 11:59")
                self.assertIn(659, vals, "must pass 10:59")
                self.assertEqual(vals, list(range(725, 0, -1)))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])

    async def test_owner_10min_repro_09_54_through_08_54_and_05_54_to_uninterrupted_fireworks(self):
        base_now = datetime(2025, 12, 31, 23, 50, 6)  # 594 s (00:09:54) before 00:00:00
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], base_now,
                duration=8, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 594.0
                await _drive(sc, target + 185.0)
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])
                cont_gifs = [d for d in sc.bridge.displays if d["name"] == "event_cont.gif"]
                # 594 s = 48 * 12 s + 9 s + 9 s = 50 balanced single-RPC uploads across 10 min
                self.assertEqual(len(cont_gifs), 50)
                vals: list[int] = []
                for cg in cont_gifs:
                    self.assertLessEqual(len(cg["data"]), 3500)
                    vals.extend(_gif_countdown_values(cg["data"], NY, dict(CFG, duration=8)))
                self.assertEqual(vals, list(range(594, 0, -1)))
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual([u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])

    async def test_full_new_year_23_47_55_through_00_03_05_with_duration_60_and_int16_safe_holds(self):
        """Full New Year scenario (23:47:55 -> 23:50:00 -> 00:00:00 -> 00:03:05) with two events
        (NY + XMAS) and duration=60 s (exercises 14.7 KB 60s count_gif +prime_b64, 60s RLE-split
        <=3000 cs days_gif, 10-minute continuous window, 00:00:00 +- 0.25 s fireworks, 0 BLE for 3 min,
        and post-climax rotation to XMAS at 00:03:00)."""
        base_now = datetime(2025, 12, 31, 23, 47, 55)  # 725 s before 00:00:00
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY, XMAS], base_now,
                duration=60, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 725.0
                await _drive(sc, target + 175.0)
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target, delta=0.25)
                self.assertEqual(
                    [u for u in sc.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [],
                    "0 BLE uploads allowed during 00:00:00..00:03:00 fireworks climax!",
                )

                await _drive(sc, target + 186.0)
                self.assertIn((1, "title"), [h["state"] for h in sc.history])
                self.assertEqual(sc.bridge.frozen_early, [])


class RealBridgeAC6951CLawsEndToEndTest(unittest.IsolatedAsyncioTestCase):
    """Drives app/main.py through the REAL bridge/bridge.py against a strict AC6951C simulator
    that enforces BOTH hardware laws:
      1) Any SEND_FILE upload while a GIF is playing freezes the GIF decoder (frozen_early if premature).
      2) Any SHOW_GIF arriving while AC6951C is still in GIF mode (without an intervening SHOW_IMG!)
         is silently ignored by AC6951C (recorded in ignored_same_mode_gif)."""

    async def test_end_to_end_real_bridge_obeys_both_ac6951c_laws(self):
        from bridge import bridge as b
        from pixeljoy import protocol as P

        clk = _FakeTime()

        class _StrictAC6951CPanel:
            def __init__(self):
                self.model = type("M", (), {"width": W, "height": H, "pid": "P0AE", "chip": "AC6951C"})()
                self.files: dict[str, bytes] = {}
                self.mode: str = ""  # "img" | "gif"
                self.active_img: str = ""
                self.active_gif: str = ""
                self.anim_until: float = 0.0
                self.anim_name: str = ""
                self.frozen_early: list[dict] = []
                self.ignored_same_mode_gif: list[str] = []
                self.slot_collisions: list[str] = []
                self.shown_gifs: list[bytes] = []

            def _on_upload(self, name: str, data: bytes) -> None:
                t0 = clk.t
                if self.mode == "gif" and self.anim_until > 0 and t0 < self.anim_until - 1e-3:
                    self.frozen_early.append({"gif": self.anim_name, "at": t0, "until": self.anim_until, "by": name})
                # Flash write stops GIF decoder on AC6951C, but mode register stays "gif" until SHOW_IMG!
                self.anim_until = 0.0
                clk.t += 0.12 + len(data) / 9000.0
                self.files[name] = data

            async def show_png(self, png: bytes, name: str | None = None) -> None:
                nm = name or "img000001"
                self._on_upload(nm, png)
                if nm == self.active_img and self.mode == "img":
                    self.slot_collisions.append(nm)
                self.mode = "img"
                self.active_img = nm

            async def show_gif(self, gif: bytes, speed: int = 600, name: str | None = None) -> None:
                nm = name or "dyn000001"
                _assert_ac6951c_gce_delays_safe(gif)
                self._on_upload(nm, gif)
                if self.mode == "gif":
                    # Real AC6951C hardware law: GIF->GIF SHOW_GIF without SHOW_IMG is ignored!
                    self.ignored_same_mode_gif.append(nm)
                    return
                if nm == self.active_gif:
                    self.slot_collisions.append(nm)
                self.mode = "gif"
                self.active_gif = nm
                self.shown_gifs.append(gif)
                _bf, base_d, _tail = _base_frames_delays(gif)
                self.anim_name = nm
                # AC6951C 0x1E1CF52 adds +100 ms SHOW_GIF startup before frame 0
                self.anim_until = clk.t + 0.10 + sum(base_d) / 1000.0

        hw = _StrictAC6951CPanel()
        old_pj, old_found, old_lock = b.panel.pj, b.panel.found, b.panel.lock
        old_data_dir, old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
        with tempfile.TemporaryDirectory() as tmp:
            try:
                b.panel.pj = hw
                b.panel.found = type("F", (), {"model": hw.model, "name": "P0AE_E721", "address": "a4:00:00:00:00:01"})()
                b.panel.lock = asyncio.Lock()
                b._reset_slot_state()
                extras.DATA_DIR = Path(tmp)
                extras.EVENTS_FILE = Path(tmp) / "events.json"
                main._reset_event_prefetch_cache()
                main._event_gif_upload_s = 0.0
                main._event_small_gif_upload_s = 0.0
                main._event_img_upload_s = 0.0

                # Start 2 min 15 s (135 s) before target with countdown_lead_min=2 (120 s):
                # exercises title_gif -> count_gif -> cont_gif seg 1 (90s) -> cont_gif seg 2 (30s) -> celebrate_gif!
                base_now = datetime(2025, 12, 31, 23, 57, 45)
                extras.save_events({
                    "active": True, "font": "pixel", "color": "ffb020",
                    "duration": 5, "countdown_lead_min": 2,
                    "items": [dict(TESTOVY), dict(XMAS)],
                })
                fake_clock = mock.Mock()
                fake_clock.time.side_effect = clk.time
                fake_clock.perf_counter.side_effect = clk.perf_counter
                with mock.patch.object(main, "time", fake_clock), \
                        mock.patch.object(main, "_now_local", lambda: base_now + timedelta(seconds=clk.t - 1000.0)), \
                        mock.patch.object(main, "_ui_lang", lambda *a: "ru"), \
                        mock.patch.object(main, "_splash_active", lambda: False), \
                        mock.patch.object(app_bridge, "_use_embedded", True), \
                        mock.patch.object(main, "_event_last_yearly_sync", 0.0):
                    target = 1000.0 + 135.0
                    while clk.t < target + 30.0:
                        await main._push_events()
                        task = main._event_prefetch_task
                        if task is not None and not task.done():
                            await asyncio.shield(task)
                        clk.t += 0.05

                self.assertEqual(hw.frozen_early, [], "no active GIF was ever frozen early by SEND_FILE")
                self.assertEqual(hw.ignored_same_mode_gif, [], "every GIF switch primed SHOW_IMG before SHOW_GIF")
                self.assertEqual(hw.slot_collisions, [], "rotating 4 slots never collided")
                self.assertGreaterEqual(len(hw.shown_gifs), 4)
                self.assertEqual(extras.load_events()["sub_stage"], "celebrate")
            finally:
                main._reset_event_prefetch_cache()
                b.panel.pj, b.panel.found, b.panel.lock = old_pj, old_found, old_lock
                b._reset_slot_state()
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file


if __name__ == "__main__":
    unittest.main()

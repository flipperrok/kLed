"""Regression tests for the continuous-countdown 60 s segment boundary.

The real AC6951C only (re)loads a GIF when SHOW_GIF switches the panel out of another
mode.  A plain GIF->GIF SHOW_GIF while the previous segment is still playing is ignored
(and a lost/HTTP-failed /show leaves the first segment on screen forever at e.g. 00:08:54).
These tests model that hardware/bridge behavior plus slow uploads, failed /show attempts,
slot collisions and non-:00 countdown starts.
"""
from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_event_transitions import (  # noqa: E402
    CFG, NY, _FakeBridge, _Scenario, _base_frames_delays, _gif_frames, _same, W, H,
)
from app import extras, main  # noqa: E402

_FRAME_MAPS: dict[tuple, dict[bytes, int]] = {}


def _frame_value_map(ev: dict, cfg: dict, max_val: int) -> dict[bytes, int]:
    key = (ev.get("id"), ev.get("color"), cfg.get("color"), cfg.get("font"), max_val)
    m = _FRAME_MAPS.get(key)
    if m is None:
        m = {extras.render_event_countdown_frame(ev, cfg, v).tobytes(): v
             for v in range(1, max_val + 1)}
        _FRAME_MAPS[key] = m
    return m


def _segment_values(raw: bytes, ev: dict, cfg: dict = CFG, max_val: int = 620) -> list[int]:
    base_frames, base_delays, tail = _base_frames_delays(raw)
    if tail and tail > extras.EVENT_LIVE_HOLD_MS:
        raise AssertionError(f"hold tail too long: {tail}")
    if any(d != 1000 for d in base_delays):
        raise AssertionError(f"countdown frames must tick at 1000 ms: {base_delays[:8]}")
    fmap = _frame_value_map(ev, cfg, max_val)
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


class SegmentBoundaryHardwareTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner_repro_never_freezes_at_08_54_with_same_mode_gif_show(self):
        # Exactly 9:54 before New Year: the first 60 s segment is 09:54 -> 08:55 and
        # the next boundary must display 08:54 and continue to 08:53 (not freeze).
        base_now = datetime(2025, 12, 31, 23, 50, 6)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, image_delay=0.2, gif_delay=0.2,
                                 duration=8, countdown_lead_min=10) as sc:
                br: _FakeBridge = sc.bridge
                br.prime_supported = True
                br.ignore_gif_same_mode = True
                target = sc.clock.t + 594.0
                await _drive(sc, target + 0.4)
                states = [h["state"] for h in sc.history]
                self.assertEqual(states[0], (0, "cont"))
                self.assertIn((0, "celebrate"), states,
                              "countdown must reach fireworks, never freeze at a segment")
                displays = [d for d in br.displays if d["name"] == "event_cont.gif"]
                self.assertGreaterEqual(len(displays), 9)
                all_vals: list[int] = []
                for d in displays:
                    self.assertLessEqual(len(d["data"]), 25500)
                    vals = _segment_values(d["data"], NY)
                    self.assertEqual(vals, list(range(vals[0], vals[0] - len(vals), -1)))
                    all_vals.extend(vals)
                self.assertEqual(all_vals, list(range(594, 0, -1)),
                                 "00:09:54 -> 00:08:54 -> 00:08:53 ... must be seamless")
                self.assertEqual(displays[0]["source"], "direct")
                for d in displays[1:]:
                    self.assertEqual(d["source"], "staged")
                    self.assertTrue(d.get("primed"), "GIF switch must enter image mode first")
                    self.assertLessEqual(d["uploaded_end"], d["show_start"] + 1e-6)
                # The 00:08:54 segment (value 534) was actually shown; it ticks through
                # 08:53... and the next 60 s segment starts at 07:54 (474), never frozen.
                idx_854 = next(i for i, d in enumerate(displays)
                               if _segment_values(d["data"], NY)[0] == 534)
                self.assertGreater(idx_854, 0)
                self.assertEqual(_segment_values(displays[idx_854 + 1]["data"], NY)[0], 474)
                # No silent GIF->GIF show was attempted in the real path.
                gif_shows = [e for e in br.show_log if e.get("op") == "show"
                             and e.get("kind") == "gif"]
                self.assertTrue(gif_shows)
                self.assertTrue(all(e.get("primed") and e.get("acked") for e in gif_shows))
                self.assertFalse(any(e.get("ignored_same_mode") for e in br.show_log))
                cel = next(d for d in br.displays if d["name"] == "event_cel.gif")
                self.assertAlmostEqual(cel["at"], target, delta=0.16)

    async def test_non_zero_second_start_slow_ble_chain(self):
        # 00:09:54-like arbitrary start, slower BLE uploads (1.2 s GIF + 0.2 s prime PNG).
        base_now = datetime(2025, 12, 31, 23, 50, 2)  # 598 s before target
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, image_delay=0.2, gif_delay=1.2,
                                 show_delay=0.1, duration=8, countdown_lead_min=10) as sc:
                br: _FakeBridge = sc.bridge
                br.prime_supported = True
                br.ignore_gif_same_mode = True
                target = sc.clock.t + (datetime(2026, 1, 1, 0, 0) - base_now).total_seconds()
                await _drive(sc, target + 0.5)
                first_shown = sc.history[0]["shown_at"]
                # Ignore preview frames replaced by the startup calibration retry itself.
                conts = [d for d in br.displays if d["name"] == "event_cont.gif"
                         and d["at"] >= first_shown - 0.01]
                self.assertGreaterEqual(len(conts), 9)
                vals: list[int] = []
                for d in conts:
                    self.assertLessEqual(len(d["data"]), 25500)
                    seg = _segment_values(d["data"], NY)
                    self.assertEqual(seg, list(range(seg[0], seg[0] - len(seg), -1)))
                    vals.extend(seg)
                self.assertEqual(vals, list(range(vals[0], 0, -1)),
                                 "slow upload must not skip or repeat seconds")
                self.assertIn((0, "celebrate"), [h["state"] for h in sc.history])
                for d in conts[1:]:
                    self.assertTrue(d.get("primed"))
                    self.assertLessEqual(d["uploaded_end"], d["show_start"] + 1e-6)
                for prev, nxt in zip(conts, conts[1:]):
                    gap = nxt["at"] - prev["at"]
                    self.assertGreaterEqual(gap, 59.85)
                    self.assertLessEqual(gap, 60.25)

    async def test_show_error_and_acked_false_retry_then_continue(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)  # 300 s
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, image_delay=0.2, gif_delay=0.5,
                                 show_delay=0.05, duration=8, countdown_lead_min=10) as sc:
                br: _FakeBridge = sc.bridge
                br.prime_supported = True
                br.ignore_gif_same_mode = True
                br.show_failures = 1
                br.show_acked_false = 1
                target = sc.clock.t + 300.0
                await _drive(sc, target + 0.5)
                self.assertIn((0, "celebrate"), [h["state"] for h in sc.history])
                shows = [e for e in br.show_log if e.get("op") == "show"]
                gif_log = [e for e in shows if e.get("kind") == "gif"]
                self.assertTrue(any(e.get("error") for e in shows), "HTTP error was retried")
                self.assertTrue(any(e.get("acked") is False for e in shows),
                                "acked=False was retried")
                self.assertTrue(any(e.get("ok") and e.get("acked") and e.get("primed")
                                    for e in gif_log))
                conts = [d for d in br.displays if d["name"] == "event_cont.gif"]
                vals: list[int] = []
                for d in conts:
                    vals.extend(_segment_values(d["data"], NY))
                self.assertEqual(vals, list(range(300, 0, -1)))
                cel = next(d for d in br.displays if d["name"] == "event_cel.gif")
                self.assertAlmostEqual(cel["at"], target, delta=0.85)

    async def test_permanent_show_failure_falls_back_to_direct_upload(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)  # 300 s
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, image_delay=0.2, gif_delay=0.5,
                                 show_delay=0.05, duration=8, countdown_lead_min=10) as sc:
                br: _FakeBridge = sc.bridge
                br.prime_supported = True
                br.ignore_gif_same_mode = True
                br.show_failures = 10_000
                target = sc.clock.t + 300.0
                await _drive(sc, target + 0.8)
                self.assertIn((0, "celebrate"), [h["state"] for h in sc.history],
                              "permanent /show failure must fall back, not freeze forever")
                shows = [e for e in br.show_log if e.get("op") == "show"]
                self.assertGreaterEqual(sum(1 for e in shows if e.get("error")), 3)
                conts = [d for d in br.displays if d["name"] == "event_cont.gif"]
                self.assertGreaterEqual(len(conts), 4)
                self.assertTrue(any(d["source"] == "direct" for d in conts[1:]))
                vals: list[int] = []
                for d in conts:
                    vals.extend(_segment_values(d["data"], NY))
                self.assertEqual(vals, sorted(set(vals), reverse=True),
                                 "fallback chain must stay strictly descending without repeats")
                self.assertLessEqual(vals[0], 300)
                self.assertGreaterEqual(vals[-1], 1)
                # Every continuation was primed in image mode before the direct /gif.
                direct_after_first = [d for d in conts[1:] if d["source"] == "direct"]
                self.assertTrue(direct_after_first)
                for d in direct_after_first:
                    self.assertTrue(any(u["kind"] == "image" for u in br.uploads
                                        if u["end"] <= d["show_start"] + 1e-6))
                cel = next(d for d in br.displays if d["name"] == "event_cel.gif")
                self.assertLess(abs(cel["at"] - target), 3.0)

    async def test_stage_timeout_is_retried_and_boundary_recovers(self):
        base_now = datetime(2025, 12, 31, 23, 55, 0)  # 300 s
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, image_delay=0.2, gif_delay=0.5,
                                 show_delay=0.05, duration=8, countdown_lead_min=10) as sc:
                br: _FakeBridge = sc.bridge
                br.prime_supported = True
                br.ignore_gif_same_mode = True
                br.stage_failures = 2  # first two background stage uploads time out
                target = sc.clock.t + 300.0
                await _drive(sc, target + 0.6)
                self.assertIn((0, "celebrate"), [h["state"] for h in sc.history])
                self.assertGreaterEqual(sum(1 for e in br.show_log
                                            if e.get("op") == "stage" and not e.get("ok")), 2)
                conts = [d for d in br.displays if d["name"] == "event_cont.gif"
                         and d["source"] == "staged"]
                self.assertTrue(conts, "stage retry must eventually stage the next segment")
                self.assertTrue(all(d.get("primed") for d in conts))


    async def test_old_bridge_without_builtin_prime_still_primes_from_app(self):
        base_now = datetime(2025, 12, 31, 23, 57, 0)  # 180 s
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY], base_now, image_delay=0.2, gif_delay=0.2,
                                 duration=8, countdown_lead_min=10) as sc:
                br: _FakeBridge = sc.bridge
                br.prime_supported = False   # old bridge ignores the prime form field
                br.prime_builtin = False     # no prime_name/prime_builtin in responses
                br.ignore_gif_same_mode = True
                target = sc.clock.t + 180.0
                await _drive(sc, target + 0.5)
                self.assertIn((0, "celebrate"), [h["state"] for h in sc.history],
                              "app-level image prime must keep GIF->GIF switching alive")
                self.assertTrue(any(u["kind"] == "image" and u["file"] == "event_prime.png"
                                    for u in br.uploads))
                self.assertFalse(any(e.get("ignored_same_mode") for e in br.show_log))
                conts = [d for d in br.displays if d["name"] == "event_cont.gif"]
                vals = []
                for d in conts:
                    vals.extend(_segment_values(d["data"], NY))
                self.assertEqual(vals, list(range(vals[0], 0, -1)))


class BridgePrimeAndSlotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bridge import bridge as b
        self.b = b
        self.old_pj, self.old_found, self.old_lock = b.panel.pj, b.panel.found, b.panel.lock
        self.pj = _AckPanel()
        b.panel.pj = self.pj
        b.panel.found = type("F", (), {"model": type("M", (), {"width": W, "height": H})(),
                                      "name": "P0AE", "address": "a4:00:00:00:00:01"})()
        b.panel.lock = asyncio.Lock()
        b._reset_slot_state()

    async def asyncTearDown(self):
        self.b.panel.pj, self.b.panel.found, self.b.panel.lock = self.old_pj, self.old_found, self.old_lock
        self.b._reset_slot_state()

    async def _stage(self, raw: bytes, *, prime: bool = False):
        from starlette.datastructures import Headers, UploadFile
        up = UploadFile(file=io.BytesIO(raw), filename="event_cont.gif", headers=Headers({}))
        return await self.b.stage(file=up, kind="gif", fit="stretch", speed=600,
                                  raw=True, prime=prime)

    async def test_stage_prime_show_primes_image_then_gif_and_acks(self):
        gif = extras.build_event_countdown_media(NY, CFG, 8, 5, "ru")["gif"]
        res = await self._stage(gif, prime=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["prime_bytes"] > 0, True)
        self.assertTrue(res["prime_name"].startswith("img"))
        self.assertEqual([u[0] for u in self.pj.uploads], [res["name"], res["prime_name"]])
        self.assertEqual(self.pj.uploads[0][1], gif)
        png = Image.open(io.BytesIO(self.pj.uploads[1][1])).convert("RGB")
        self.assertTrue(_same(png, _gif_frames(gif)[0][0]))
        self.assertEqual(self.pj.cmds, [], "staging must not display/change the screen")
        shown = await self.b.show_staged(self.b.ShowReq(kind="gif", name=res["name"], speed=600))
        self.assertTrue(shown["ok"] and shown["primed"] and shown["acked"])
        self.assertEqual([c[0] for c in self.pj.cmds], [0x0B, 0x0C])
        self.assertIn(res["prime_name"].encode(), self.pj.cmds[0][1])
        self.assertIn(res["name"].encode(), self.pj.cmds[1][1])
        self.assertLess(len(self.pj.cmds[1][1]), 40)
        self.assertEqual(self.b._active_gif_name, res["name"])
        self.assertEqual(self.b._active_img_name, "")

    async def test_stage_never_reuses_active_or_pending_slot(self):
        gif = extras.build_event_countdown_media(NY, CFG, 8, 5, "ru")["gif"]
        first = await self._stage(gif, prime=True)
        await self.b.show_staged(self.b.ShowReq(kind="gif", name=first["name"], speed=600))
        active = first["name"]
        names = []
        for _ in range(7):
            res = await self._stage(gif, prime=True)
            self.assertNotEqual(res["name"], active, "staged GIF overwrote active slot")
            names.append(res["name"])
        self.assertIn("dyn000002", names)
        self.assertIn("dyn000003", names)
        self.assertIn("dyn000004", names)
        # No failed/retried stage upload ever overwrote the active filename.
        self.assertTrue(all(name != active for name in names))

    async def test_show_reports_nack_for_retry_logic(self):
        gif = extras.build_event_countdown_media(NY, CFG, 8, 5, "ru")["gif"]
        self.pj.nack = True
        res = await self._stage(gif, prime=True)
        shown = await self.b.show_staged(self.b.ShowReq(kind="gif", name=res["name"], speed=600))
        self.assertTrue(shown["ok"])
        self.assertIs(shown["acked"], False, "missing panel ACK must be visible to the app")


class _AckPanel:
    def __init__(self):
        self.model = type("M", (), {"width": W, "height": H})()
        self.uploads: list[tuple[str, bytes]] = []
        self.cmds: list[tuple[int, bytes]] = []
        self.nack = False

    async def upload(self, name: str, data: bytes) -> None:
        self.uploads.append((name, data))

    async def _send_cmd(self, cmd: int, payload: bytes) -> None:
        self.cmds.append((cmd, payload))

    async def _expect(self, *, cmd=None, heads=(0xA1,), timeout: float = 5.0):
        payload = b"\x00" if self.nack else b"\x01"
        return types.SimpleNamespace(payload=payload, raw=bytes([0xA1, cmd or 0]) + payload)


if __name__ == "__main__":
    unittest.main()

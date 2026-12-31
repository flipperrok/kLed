"""Hardware regression tests for AC6951C + ESP32 gateway v2.8.2 (owner 00:08:54 & fireworks freeze repros)."""
from __future__ import annotations

import asyncio
import base64
import io
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_event_transitions import (  # noqa: E402
    CFG, NY, XMAS, W, H, _FakeBridge, _FakeTime, _Scenario,
)
from test_event_continuous import _png_value  # noqa: E402
from app import extras, main  # noqa: E402


async def _drive(sc: _Scenario, until_clock: float, dt: float = 0.05) -> None:
    while sc.clock.t < until_clock:
        await main._push_events()
        await sc.settle()
        sc._record(extras.load_events())
        sc.clock.t += dt


class AC6951CHardwareReproTest(unittest.IsolatedAsyncioTestCase):
    async def test_ac6951c_model_detects_any_background_upload_freezing_active_gif(self):
        """Sanity check: FakeBridge's AC6951C model immediately flags any BLE upload during a playing GIF."""
        clk = _FakeTime()
        br = _FakeBridge(clk, image_delay=0.2, gif_delay=0.4)
        cel = extras.build_event_celebrate_media(NY, CFG, "ru")["gif"]
        await br.call("POST", "/gif", files={"file": ("event_cel.gif", cel, "image/gif")},
                      data={"speed": "600", "raw": "true"})
        self.assertEqual(br.frozen_early, [])
        # Simulate the old broken v0.17.12 background /stage arriving 1.5 s into fireworks:
        clk.t += 1.5
        png = extras._encode_png(extras.render_event_title_frame(NY, CFG))
        await br.call("POST", "/stage", files={"file": ("next.png", png, "image/png")},
                      data={"kind": "image"})
        self.assertEqual(len(br.frozen_early), 1)
        self.assertEqual(br.frozen_early[0]["anim_name"], "event_cel.gif")
        self.assertEqual(len(br.stage_calls), 1)

    async def test_owner_10min_repro_09_54_through_08_54_and_05_54_to_uninterrupted_fireworks(self):
        """Exact owner repro: 00:09:54 remaining with countdown_lead_min=10.
        Must tick every single second through 00:08:54, 00:05:54 down to 00:00:01 via 1 Hz PNG,
        never show 00:00:00, switch at 00:00:00 to event_cel.gif, and make 0 BLE calls during fireworks."""
        base_now = datetime(2025, 12, 31, 23, 50, 6)  # 594 s (00:09:54) before 00:00:00
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY], base_now, image_delay=0.18, gif_delay=0.45,
                duration=8, countdown_lead_min=10,
            ) as sc:
                target = sc.clock.t + 594.0
                # Run the entire 9m54s countdown PLUS 120 s of fireworks!
                await _drive(sc, target + 120.0)

                self.assertEqual(sc.bridge.stage_calls, [], "POST /stage and /show are completely banned")
                self.assertEqual(sc.bridge.frozen_early, [], "no animated GIF may ever be frozen early")

                states = [h["state"] for h in sc.history]
                self.assertEqual(states[0], (0, "cont"))
                self.assertIn((0, "celebrate"), states)

                cds = [d for d in sc.bridge.displays if d["name"] == "event_cd.png"]
                vals = [_png_value(d["data"], NY) for d in cds]
                self.assertEqual(vals[0], 594, "must start at 00:09:54")
                self.assertIn(534, vals, "must pass 00:08:54")
                self.assertIn(533, vals, "must continue past 00:08:54 to 00:08:53 without freezing")
                self.assertIn(354, vals, "must pass 00:05:54")
                self.assertEqual(vals[-1], 1, "must end countdown on 00:00:01, never 00:00:00")
                self.assertEqual(vals, list(range(594, 0, -1)),
                                 "all 594 seconds 09:54 -> 00:01 must tick 1:1 without skips or duplicates")

                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1, "event_cel.gif must be sent once at 00:00:00")
                self.assertAlmostEqual(cels[0]["at"], target, delta=0.35)

                ble_after_fireworks = [u for u in sc.bridge.uploads if u["start"] > cels[0]["at"] + 1e-6]
                self.assertEqual(
                    ble_after_fireworks, [],
                    "0 BLE requests may touch the panel while fireworks play!",
                )

    async def test_slow_ble_non_zero_second_countdown_and_long_days_scroll_never_freeze(self):
        base_now = datetime(2025, 12, 31, 23, 56, 53)  # 187 s (00:03:07) before target
        long_days_ev = {
            "id": "e_long", "name": "Юбилей компании", "date": "2027-01-01", "time": "00:00",
            "icon": "gift", "color": "ff8840", "yearly": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [NY, long_days_ev], base_now,
                image_delay=0.35, gif_delay=0.95, duration=6, countdown_lead_min=2,
            ) as sc:
                target = sc.clock.t + 187.0
                # First 67 s rotate between NY and long_days_ev ("365 дней" scrolling days_gif),
                # then last 120 s count down continuously to fireworks + 190 s (post-climax rotation).
                await _drive(sc, target + 195.0)
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [],
                                 "neither scrolling '365 дней' nor titles nor fireworks may freeze early")
                cont_h = next(h for h in sc.history if h["state"] == (0, "cont"))
                cont_pngs = [
                    d for d in sc.bridge.displays
                    if d["name"] == "event_cd.png" and d["at"] >= cont_h["shown_at"] - 1e-6
                ]
                vals = [_png_value(d["data"], NY) for d in cont_pngs]
                self.assertEqual(vals, list(range(vals[0], 0, -1)))
                self.assertEqual(vals[-1], 1)
                cels = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertGreaterEqual(len(cels), 1)
                # Zero BLE calls during the 180 s fireworks climax window [cels[0]["at"], target + 180].
                during_climax = [
                    u for u in sc.bridge.uploads
                    if cels[0]["at"] + 1e-6 < u["start"] < target + 180.0 - 1e-3
                ]
                self.assertEqual(during_climax, [], "0 BLE traffic during 3-minute climax!")


class GatewayPanelClientV282CompatTest(unittest.IsolatedAsyncioTestCase):
    """Verify GatewayPanelClient uses only ESP32 gateway v2.8.2 RPCs and clean GIF->GIF slot rotation."""

    async def test_gateway_panel_client_png_and_gif_rpc_sequence(self):
        from bridge import bridge as b
        from pixeljoy import protocol as P

        calls: list[tuple[str, dict]] = []

        class _FakeGatewayConn:
            async def call(self, op: str, timeout: float = 10.0, **params):
                calls.append((op, params))
                return {"ok": True}

            async def _call_timed(self, op: str, timeout: float = 10.0, **params):
                calls.append((op, params))
                if op in ("upload_small", "upload_end"):
                    res = {"ok": True, "payload": base64.b64encode(b"\x01").decode("ascii")}
                    if "after_cmd" in params:
                        res["shown_ack"] = True
                    return res
                return {"ok": True, "got": 4096}

        b._reset_slot_state()
        try:
            model = P.load_models()[0]
            gw = b.GatewayPanelClient(_FakeGatewayConn(), model, mtu=512)

            # 1) 1 Hz countdown PNG -> single combined upload_small + after_cmd=SHOW_IMG (0x0B)
            png = extras._encode_png(extras.render_event_countdown_frame(NY, CFG, 534))
            await gw.show_png(png)
            self.assertEqual([op for op, _ in calls], ["upload_small"])
            self.assertEqual(calls[0][1]["name"], "img000001")
            self.assertEqual(calls[0][1]["after_cmd"], P.Cmd.SHOW_IMG)

            # 2) Compact RLE static days GIF (~537 B <= 3500 B) -> upload_small + send_cmd(SHOW_GIF), NO expect!
            calls.clear()
            small_gif = extras.build_event_days_screen_media(XMAS, CFG, 7, False, "ru")["gif"]
            self.assertLessEqual(len(small_gif), 3500)
            await gw.show_gif(small_gif, 600)
            self.assertEqual([op for op, _ in calls], ["upload_small", "send_cmd"])
            self.assertEqual(calls[0][1]["name"], "dyn000001")
            self.assertEqual(calls[1][1]["cmd"], P.Cmd.SHOW_GIF)

            # 3) GIF -> GIF transition to compact fireworks GIF (~10.6 KB > 3500 B) -> rotates to dyn000002,
            # uses chunked upload_begin/upload_chunk/upload_end + send_cmd(SHOW_GIF), NO expect timeout!
            calls.clear()
            cel_gif = extras.build_event_celebrate_media(NY, CFG, "ru")["gif"]
            self.assertGreater(len(cel_gif), 3500)
            self.assertLessEqual(len(cel_gif), 12000)
            await gw.show_gif(cel_gif, 600)
            ops = [op for op, _ in calls]
            self.assertEqual(ops[0], "upload_begin")
            self.assertTrue(all(op == "upload_chunk" for op in ops[1:-2]))
            self.assertEqual(ops[-2:], ["upload_end", "send_cmd"])
            self.assertEqual(calls[0][1]["name"], "dyn000002", "GIF->GIF must rotate to next dyn slot")
            self.assertEqual(calls[-1][1]["cmd"], P.Cmd.SHOW_GIF)
            self.assertNotIn("expect", ops, "SHOW_GIF must never block ESP32 on a 600ms opExpect")
        finally:
            b._reset_slot_state()


if __name__ == "__main__":
    unittest.main()

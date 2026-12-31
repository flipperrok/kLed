"""Regression tests for full scroll completion in Events & Playlist and countdown_lead_min priority."""
from __future__ import annotations

import io
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
ROOT = TESTS_DIR.parent

from test_event_transitions import (  # noqa: E402
    CFG, XMAS, W, H, _FakeBridge, _FakeTime, _gif_frames, _same,
)
from test_event_continuous import _png_value  # noqa: E402
from app import extras, fonts as kfonts, main  # noqa: E402
from bridge import textfx  # noqa: E402

NY_BANG = {
    "id": "ny_bang",
    "name": "Новый год !",
    "date": "2026-01-01",
    "time": "00:00",
    "icon": "tree",
    "color": "30d0ff",
    "yearly": False,
}


class _PlaylistFakeBridge(_FakeBridge):
    """Extends _FakeBridge with /text/preview and /text/fx for end-to-end Playlist text steps."""

    async def panel_size(self) -> tuple[int, int]:
        return (W, H)

    async def call_raw(self, method: str, path: str, **kw):
        if path == "/text/preview":
            body = kw.get("json") or {}
            txt = str(body.get("text") or "")
            tw = kfonts.render_strip_mask(txt, size=kfonts.FIXED_FONT_SIZE, panel_h=H).width
            return types.SimpleNamespace(headers={"x-text-width": str(tw)}, content=b"")
        return types.SimpleNamespace(headers={}, content=b"")

    async def post_json(self, path: str, payload: dict) -> dict:
        if path == "/text/fx":
            txt = str(payload.get("text") or "")
            speed = int(payload.get("speed", 25))
            eff = str(payload.get("effect") or "scroll_left")
            rows_list = kfonts.rasterize_glyph_rows(txt, size=kfonts.FIXED_FONT_SIZE, panel_h=H)
            glyphs = [types.SimpleNamespace(rows=r, width=len(r[0]) if r else 0, height=len(r)) for r in rows_list]
            raw, mkind, interval, n_frames, _final = textfx.fx_media(
                eff, glyphs, W, H, (255, 176, 32), speed, rainbow=bool(payload.get("rainbow")), once=False,
            )
            if mkind == "gif":
                await self.call("POST", "/gif",
                                files={"file": ("text_fx.gif", raw, "image/gif")},
                                data={"speed": "600", "raw": "true"})
            else:
                await self.call("POST", "/image",
                                files={"file": ("text_fx.png", raw, "image/png")},
                                data={"fit": "stretch"})
            return {"ok": True, "effect": eff, "kind": mkind, "interval": interval, "frames": n_frames}
        return {"ok": True}


class _PlaylistEnv:
    """Isolated runtime environment driving _push_clock + _push_events + _playlist_tick."""

    def __init__(self, tmp: str, base_now: datetime, image_delay: float = 0.15, gif_delay: float = 0.25):
        self.tmp = Path(tmp)
        self.base_now = base_now
        self.clock = _FakeTime()
        self.bridge = _PlaylistFakeBridge(self.clock, image_delay=image_delay, gif_delay=gif_delay)
        self.patchers = []

    async def __aenter__(self):
        self._saved = (
            extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
            main.DATA_DIR, main.CLOCK_FILE, main.PANEL_STATE_FILE,
        )
        extras.DATA_DIR = self.tmp
        extras.EVENTS_FILE = self.tmp / "events.json"
        extras.PLAYLIST_FILE = self.tmp / "playlist.json"
        main.DATA_DIR = self.tmp
        main.CLOCK_FILE = self.tmp / "clock.json"
        main.PANEL_STATE_FILE = self.tmp / "panel_state.json"
        main._reset_event_prefetch_cache()
        main._event_gif_upload_s = 0.0
        main._event_small_gif_upload_s = 0.0
        main._event_img_upload_s = 0.0
        main._event_cd_lead = 0.15
        main._playlist_text_state = {"started_at": 0.0, "scrolls": False, "cycle_s": 0.0, "text": ""}
        main._playlist_is_active_fast = False

        fake_clock = mock.Mock()
        fake_clock.time.side_effect = self.clock.time
        fake_clock.perf_counter.side_effect = self.clock.perf_counter
        for p in (
            mock.patch.object(main, "time", fake_clock),
            mock.patch.object(
                main, "_now_local",
                lambda: self.base_now + timedelta(seconds=self.clock.t - 1000.0),
            ),
            mock.patch.object(main, "_ui_lang", lambda *a: "ru"),
            mock.patch.object(main, "_splash_active", lambda: False),
            mock.patch.object(main, "_alarm_holding", False),
            mock.patch.object(main, "bridge", self.bridge),
            mock.patch.object(main, "_event_last_yearly_sync", 0.0),
        ):
            p.start()
            self.patchers.append(p)
        return self

    async def __aexit__(self, *exc):
        task = main._event_prefetch_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        main._reset_event_prefetch_cache()
        main._playlist_off()
        for p in reversed(self.patchers):
            p.stop()
        (
            extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
            main.DATA_DIR, main.CLOCK_FILE, main.PANEL_STATE_FILE,
        ) = self._saved

    async def step(self, dt: float = 0.05) -> None:
        await main._push_clock()
        await main._push_events()
        task = main._event_prefetch_task
        if task is not None and not task.done():
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        await main._playlist_tick()
        self.clock.t += dt

    async def drive(self, seconds: float, dt: float = 0.05) -> None:
        until = self.clock.t + seconds
        while self.clock.t < until:
            await self.step(dt)


class EventsNeverCutScrollingTitleTest(unittest.IsolatedAsyncioTestCase):
    async def test_novy_god_bang_with_duration_5_scrolls_completely_off_left_before_countdown(self):
        """Owner case: 'Новый год !' with duration=5 must NOT cut at 5.0 s (around letter 'й');
        it must scroll ~7+ s until completely gone behind the left edge, then show 5 s countdown."""
        base_now = datetime(2025, 12, 31, 18, 0, 0)  # 6 h before New Year
        cfg5 = {"font": "pixel", "color": "ffb020", "duration": 5, "countdown_lead_min": 10}
        tw = extras.event_title_mask(cfg5, NY_BANG["name"]).width
        self.assertGreater(tw, W)
        expected_scroll_s = (W + tw + extras.EVENT_SCROLL_MARGIN) / extras.EVENT_SCROLL_SPEED
        self.assertGreater(expected_scroll_s, 7.0, "'Новый год !' full scroll is > 7 s (> 5 s duration)")

        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now, image_delay=0.15, gif_delay=0.25) as env:
                extras.save_events({**cfg5, "active": True, "items": [dict(NY_BANG)]})
                await env.step(0.05)
                title_shown = float(extras.load_events()["shown_at"])
                self.assertEqual(extras.load_events()["sub_stage"], "title")

                # At t = title_shown + 5.0 s (configured 'Смена экранов, с' = 5):
                # MUST still be on 'title', zero countdown PNGs sent yet!
                while env.clock.t < title_shown + 5.2:
                    await env.step(0.05)
                st_at_5s = extras.load_events()
                self.assertEqual(st_at_5s["sub_stage"], "title",
                                 "duration=5 must NEVER cut 'Новый год !' at 5.0 s!")
                self.assertFalse(any(d["name"] == "event_cd.png" for d in env.bridge.displays))

                # Drive past full scroll exit (~7.65 s) -> now countdown starts and runs 5 s.
                while env.clock.t < title_shown + expected_scroll_s + 0.5:
                    await env.step(0.05)
                    if extras.load_events()["sub_stage"] == "count":
                        break
                self.assertEqual(extras.load_events()["sub_stage"], "count")
                first_cd = next(d for d in env.bridge.displays if d["name"] == "event_cd.png")
                self.assertGreaterEqual(
                    first_cd["start"] - title_shown,
                    expected_scroll_s - 1e-3,
                    "countdown upload started before 'Новый год !' completely exited the left edge!",
                )
                self.assertEqual(env.bridge.frozen_early, [])
                self.assertEqual(env.bridge.stage_calls, [])

    def test_preview_gif_preserves_full_left_edge_exit_even_when_subsampled(self):
        base_now = datetime(2025, 12, 31, 18, 0, 0)
        for duration in (5, 30):
            cfg = {"font": "pixel", "color": "ffb020", "duration": duration, "countdown_lead_min": 10}
            media = extras.build_event_media(NY_BANG, cfg, base_now, False, "ru")
            self.assertLessEqual(len(media["gif"]), 25500)
            frames, delays = _gif_frames(media["gif"])
            first_cd_idx = next(i for i, d in enumerate(delays) if d >= 1000)
            self.assertGreater(first_cd_idx, 10)
            # Frame immediately preceding the first countdown frame MUST be 100% blank
            # (meaning 'Новый год !' completely exited behind the left edge!).
            self.assertIsNone(
                frames[first_cd_idx - 1].getbbox(),
                f"preview at duration={duration} clipped 'Новый год !' before full left-edge exit",
            )


class PlaylistBoundaryAndPriorityTest(unittest.IsolatedAsyncioTestCase):
    async def test_playlist_events_step_5s_finishes_scroll_and_5s_countdown_before_clock(self):
        """Playlist: step 0 = events (5 s), step 1 = clock (10 s), event = 'Новый год !' (<24h, events.duration=5).
        Must NOT cut 'Новый год !' at 5 s on letter 'й': waits for full title scroll (~7.65 s) +
        5 s countdown (max by Events 'Смена экранов, с'), then switches cleanly to clock!"""
        base_now = datetime(2025, 12, 31, 18, 0, 0)  # 6 h before New Year
        cfg5 = {"font": "pixel", "color": "ffb020", "duration": 5, "countdown_lead_min": 10}
        title_s = extras.event_title_duration(NY_BANG, cfg5)

        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now, image_delay=0.15, gif_delay=0.25) as env:
                extras.save_events({**cfg5, "active": False, "items": [dict(NY_BANG), dict(XMAS)]})
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [
                        {"type": "events", "duration": 5},
                        {"type": "clock", "duration": 6},
                    ],
                })
                await main.playlist_start()
                t_start = env.clock.t

                # At t = +5.5 s (past playlist step duration=5 s): still on Events title!
                await env.drive(5.5)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertTrue(extras.load_events()["active"])
                self.assertEqual(extras.load_events()["sub_stage"], "title")

                # At t = +9.0 s: title finished (~7.9 s), now inside the 5 s countdown (NOT clock yet!).
                await env.drive(3.5)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(extras.load_events()["sub_stage"], "count")

                # Drive until Playlist transitions to step 1 (clock).
                switched_at = None
                for _ in range(200):
                    await env.step(0.05)
                    if extras.load_playlist()["current"] == 1:
                        switched_at = env.clock.t
                        break
                self.assertIsNotNone(switched_at, "Playlist never advanced to clock after event finished")
                # Total time on events step = gif_upload + full title scroll + 5.0 s countdown!
                elapsed_step = switched_at - t_start
                self.assertGreaterEqual(elapsed_step, title_s + 5.0 - 0.1)
                self.assertLessEqual(elapsed_step, title_s + 5.0 + 0.8)

                # Exactly 5 countdown PNGs were shown for NY_BANG, and NO second event title was started before clock!
                cd_pngs = [d for d in env.bridge.displays if d["name"] == "event_cd.png"]
                self.assertEqual(len(cd_pngs), 5, "countdown in playlist must be capped at Events duration=5 s")
                title_gifs = [d for d in env.bridge.displays if d["name"] == "event_title.gif"]
                self.assertEqual(len(title_gifs), 1, "must switch to clock right after count without starting next title")
                self.assertEqual(env.bridge.frozen_early, [])
                self.assertEqual(env.bridge.stage_calls, [])

                # Bonus: after clock's 6 s step finishes, Playlist returns to events and shows event #2 (XMAS)!
                await env.drive(7.0)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(extras.load_events()["idx"], 1, "next playlist cycle must rotate to second event")

    async def test_playlist_scrolling_text_step_never_cuts_mid_line(self):
        """Playlist with a scrolling 'text' step (duration=4 s, full scroll ~12+ s) waits for the
        complete scroll pass to exit the left edge before switching to clock."""
        base_now = datetime(2025, 12, 20, 12, 0, 0)
        long_text = "С Новым годом и Рождеством, друзья!"
        scrolls, expected_cycle_s = main._text_scroll_cycle_info(long_text, speed=25, effect="auto")
        self.assertTrue(scrolls)
        self.assertGreater(expected_cycle_s, 10.0)

        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now, image_delay=0.15, gif_delay=0.25) as env:
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [
                        {"type": "text", "text": long_text, "speed": 25, "duration": 4},
                        {"type": "clock", "duration": 10},
                    ],
                })
                await main.playlist_start()
                text_started = float(main._playlist_text_state["started_at"])
                actual_cycle = float(main._playlist_text_state["cycle_s"])
                self.assertGreater(actual_cycle, 10.0)

                # At +5 s and +9 s (well past step duration=4 s), scrolling text is still mid-pass!
                await env.drive(5.0)
                self.assertEqual(extras.load_playlist()["current"], 0, "must not cut scrolling text at 5 s")
                await env.drive(4.0)
                self.assertEqual(extras.load_playlist()["current"], 0, "must not cut scrolling text at 9 s")

                # Switches right after the full scroll pass finishes.
                switched_at = None
                for _ in range(int((actual_cycle + 5.0) / 0.05)):
                    await env.step(0.05)
                    if extras.load_playlist()["current"] == 1:
                        switched_at = env.clock.t
                        break
                self.assertIsNotNone(switched_at)
                self.assertGreaterEqual(switched_at - text_started, actual_cycle - 0.1)
                self.assertLessEqual(switched_at - text_started, actual_cycle + 0.5)
                self.assertEqual(env.bridge.frozen_early, [])

                # Also verify multi-pass: if step duration lands mid-pass 2 (cycle + 2 s), it finishes pass 2!
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [
                        {"type": "text", "text": long_text, "speed": 25, "duration": int(actual_cycle) + 2},
                        {"type": "clock", "duration": 5},
                    ],
                })
                await main.playlist_start()
                t2_start = float(main._playlist_text_state["started_at"])
                cyc2 = float(main._playlist_text_state["cycle_s"])
                await env.drive(cyc2 + 3.0)
                self.assertEqual(extras.load_playlist()["current"], 0, "must not cut pass 2 mid-scroll")
                switched2 = None
                for _ in range(int((cyc2 + 5.0) / 0.05)):
                    await env.step(0.05)
                    if extras.load_playlist()["current"] == 1:
                        switched2 = env.clock.t
                        break
                self.assertIsNotNone(switched2)
                self.assertGreaterEqual(switched2 - t2_start, 2 * cyc2 - 0.1)
                self.assertLessEqual(switched2 - t2_start, 2 * cyc2 + 0.5)

    async def test_playlist_preempts_and_holds_events_during_countdown_lead_min_and_fireworks(self):
        """When <= countdown_lead_min minutes remain before an event, Playlist preempts other steps
        to 'events', holds the continuous 1 Hz PNG countdown down to 00:01 -> 00:00:00 fireworks,
        keeps fireworks uninterrupted for the 180 s climax, and resumes playlist rotation after 180 s."""
        # Start 3 min 10 s (190 s) before New Year with countdown_lead_min = 3 (180 s window):
        # first 10 s run on step 0 (clock), then at 03:00 remaining Playlist preempts to events!
        base_now = datetime(2025, 12, 31, 23, 56, 50)
        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now, image_delay=0.15, gif_delay=0.25) as env:
                extras.save_events({
                    "active": False, "font": "pixel", "color": "ffb020",
                    "duration": 5, "countdown_lead_min": 3,
                    "items": [dict(NY_BANG)],
                })
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [
                        {"type": "clock", "duration": 30},
                        {"type": "events", "duration": 5},
                    ],
                })
                await main.playlist_start()
                target_wall = env.clock.t - 0.15 + 190.0  # base_now + 190 s = 00:00:00 (clock_start pushed 1 PNG = 0.15s)

                # Before 03:00 threshold (first 5 s): stays on clock (step 0).
                await env.drive(5.0)
                self.assertEqual(extras.load_playlist()["current"], 0)

                # Cross 03:00 threshold (+7 s -> 178 s left): Playlist preempts clock -> events (step 1, cont)!
                await env.drive(7.0)
                self.assertEqual(extras.load_playlist()["current"], 1,
                                 "Playlist must preempt clock when entering countdown_lead_min=3 window")
                self.assertEqual(extras.load_events()["sub_stage"], "cont")

                # Drive all the way past 00:00:00 AND 170 s into fireworks climax:
                # Playlist MUST hold step 1 (events) the entire time despite step duration=5 s!
                while env.clock.t < target_wall + 170.0:
                    await env.step(0.05)
                    self.assertEqual(
                        extras.load_playlist()["current"], 1,
                        f"Playlist switched away from events during countdown/climax at t={env.clock.t:.2f}!",
                    )

                cds = [d for d in env.bridge.displays if d["name"] == "event_cd.png"]
                vals = [_png_value(d["data"], NY_BANG, dict(CFG, duration=5)) for d in cds]
                self.assertEqual(vals[0], 180)
                self.assertEqual(vals, list(range(180, 0, -1)))

                cels = [d for d in env.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                after_cel_during_climax = [
                    u for u in env.bridge.uploads if u["start"] > cels[0]["at"] + 1e-6
                ]
                self.assertEqual(after_cel_during_climax, [], "0 BLE uploads during 180 s fireworks climax!")

                # Advance past 180 s climax -> Playlist cleanly resumes rotation to step 0 (clock)!
                while env.clock.t < target_wall + 185.0:
                    await env.step(0.05)
                self.assertEqual(extras.load_playlist()["current"], 0,
                                 "Playlist must resume normal rotation after the 3-minute fireworks climax")
                self.assertEqual(env.bridge.frozen_early, [])
                self.assertEqual(env.bridge.stage_calls, [])


if __name__ == "__main__":
    unittest.main()

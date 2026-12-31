"""Regression tests for full scroll completion in Events & Playlist and countdown_lead_min priority."""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
ROOT = TESTS_DIR.parent

from test_event_transitions import (  # noqa: E402
    CFG, XMAS, W, H, _FakeBridge, _FakeTime, _base_frames_delays, _gif_frames,
)
from test_event_continuous import _gif_countdown_values  # noqa: E402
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
    """Isolated runtime environment driving _push_clock + _push_weather + _push_events + _playlist_tick."""

    def __init__(self, tmp: str, base_now: datetime,
                 image_delay: float | None = None, gif_delay: float | None = None):
        self.tmp = Path(tmp)
        self.base_now = base_now
        self.clock = _FakeTime()
        self.bridge = _PlaylistFakeBridge(self.clock, image_delay=image_delay, gif_delay=gif_delay)
        self.patchers = []

    async def __aenter__(self):
        from app import weather
        self._saved = (
            extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
            main.DATA_DIR, main.CLOCK_FILE, main.PANEL_STATE_FILE,
            weather.DATA_DIR, weather.STATE_FILE,
        )
        extras.DATA_DIR = self.tmp
        extras.EVENTS_FILE = self.tmp / "events.json"
        extras.PLAYLIST_FILE = self.tmp / "playlist.json"
        main.DATA_DIR = self.tmp
        main.CLOCK_FILE = self.tmp / "clock.json"
        main.PANEL_STATE_FILE = self.tmp / "panel_state.json"
        weather.DATA_DIR = self.tmp
        weather.STATE_FILE = self.tmp / "weather.json"
        main._reset_event_prefetch_cache()
        main._event_gif_upload_s = 0.0
        main._event_small_gif_upload_s = 0.0
        main._event_img_upload_s = 0.0
        main._event_ble_scale = 0.0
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
        from app import weather
        (
            extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
            main.DATA_DIR, main.CLOCK_FILE, main.PANEL_STATE_FILE,
            weather.DATA_DIR, weather.STATE_FILE,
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
        base_now = datetime(2025, 12, 31, 18, 0, 0)  # 6 h before New Year
        cfg5 = {"font": "pixel", "color": "ffb020", "duration": 5, "countdown_lead_min": 10}
        tw = extras.event_title_mask(cfg5, NY_BANG["name"]).width
        expected_scroll_s = (W + tw + extras.EVENT_SCROLL_MARGIN) / extras.EVENT_SCROLL_SPEED
        self.assertGreater(expected_scroll_s, 7.0)

        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now, image_delay=0.15, gif_delay=0.25) as env:
                extras.save_events({**cfg5, "active": True, "items": [dict(NY_BANG)]})
                await env.step(0.05)
                title_shown = float(extras.load_events()["shown_at"])
                self.assertEqual(extras.load_events()["sub_stage"], "title")

                while env.clock.t < title_shown + 5.2:
                    await env.step(0.05)
                self.assertEqual(extras.load_events()["sub_stage"], "title",
                                 "duration=5 must NEVER cut 'Новый год !' at 5.0 s!")
                self.assertFalse(any(d["name"] == "event_count.gif" for d in env.bridge.displays))

                while env.clock.t < title_shown + expected_scroll_s + 0.8:
                    await env.step(0.05)
                    if extras.load_events()["sub_stage"] == "count":
                        break
                self.assertEqual(extras.load_events()["sub_stage"], "count")
                first_cd = next(d for d in env.bridge.displays if d["name"] == "event_count.gif")
                self.assertGreaterEqual(first_cd["start"] - title_shown, expected_scroll_s - 1e-3)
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
            self.assertIsNone(frames[first_cd_idx - 1].getbbox())


class PlaylistBoundaryAndPriorityTest(unittest.IsolatedAsyncioTestCase):
    async def test_playlist_events_step_5s_finishes_scroll_and_5s_countdown_before_clock(self):
        base_now = datetime(2025, 12, 31, 18, 0, 0)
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

                await env.drive(5.5)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(extras.load_events()["sub_stage"], "title")

                await env.drive(3.5)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(extras.load_events()["sub_stage"], "count")

                switched_at = None
                for _ in range(250):
                    await env.step(0.05)
                    if extras.load_playlist()["current"] == 1:
                        switched_at = env.clock.t
                        break
                self.assertIsNotNone(switched_at)
                elapsed_step = switched_at - t_start
                self.assertGreaterEqual(elapsed_step, title_s + 4.0)
                self.assertLessEqual(elapsed_step, title_s + 6.5)

                cnt_gifs = [d for d in env.bridge.displays if d["name"] == "event_count.gif"]
                self.assertEqual(len(cnt_gifs), 1)
                base_f, _base_d, _tail = _base_frames_delays(cnt_gifs[0]["data"])
                self.assertEqual(len(base_f), 5, "countdown in playlist must be capped at Events duration=5 s")
                title_gifs = [d for d in env.bridge.displays if d["name"] == "event_title.gif"]
                self.assertEqual(len(title_gifs), 1)
                self.assertEqual(env.bridge.frozen_early, [])
                self.assertEqual(env.bridge.stage_calls, [])

                await env.drive(7.0)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(extras.load_events()["idx"], 1)

    async def test_playlist_scrolling_text_step_never_cuts_mid_line(self):
        base_now = datetime(2025, 12, 20, 12, 0, 0)
        long_text = "С Новым годом и Рождеством, друзья!"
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

                await env.drive(9.0)
                self.assertEqual(extras.load_playlist()["current"], 0)

                switched_at = None
                for _ in range(int((actual_cycle + 5.0) / 0.05)):
                    await env.step(0.05)
                    if extras.load_playlist()["current"] == 1:
                        switched_at = env.clock.t
                        break
                self.assertIsNotNone(switched_at)
                self.assertGreaterEqual(switched_at - text_started, actual_cycle - 0.1)
                self.assertLessEqual(switched_at - text_started, actual_cycle + 0.6)

    async def test_playlist_preempts_and_holds_events_during_countdown_lead_min_and_fireworks(self):
        base_now = datetime(2025, 12, 31, 23, 56, 50)  # 190 s before New Year
        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now) as env:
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
                target_wall = 1000.0 + 190.0

                await env.drive(5.0)
                self.assertEqual(extras.load_playlist()["current"], 0)

                await env.drive(7.0)
                self.assertEqual(extras.load_playlist()["current"], 1)
                self.assertEqual(extras.load_events()["sub_stage"], "cont")

                while env.clock.t < target_wall + 170.0:
                    await env.step(0.05)
                    self.assertEqual(extras.load_playlist()["current"], 1)

                conts = [d for d in env.bridge.displays if d["name"] == "event_cont.gif"]
                vals: list[int] = []
                for cg in conts:
                    self.assertLessEqual(len(cg["data"]), 3500)
                    vals.extend(_gif_countdown_values(cg["data"], NY_BANG, dict(CFG, duration=5)))
                self.assertEqual(vals, list(range(180, 0, -1)))

                cels = [d for d in env.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target_wall, delta=0.25)
                self.assertEqual([u for u in env.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [])

                while env.clock.t < target_wall + 185.0:
                    await env.step(0.05)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(env.bridge.frozen_early, [])
                self.assertEqual(env.bridge.stage_calls, [])

    async def test_full_new_year_playlist_clock_weather_events_23_47_55_to_00_03_05(self):
        """Full New Year Playlist scenario (23:47:55 -> 23:50:00 -> 00:00:00 -> 00:03:05) with
        clock -> weather -> events under honest byte-proportional BLE physics."""
        from app import weather
        base_now = datetime(2025, 12, 31, 23, 47, 55)  # 725 s before 00:00:00
        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now) as env:
                weather.save_state({
                    "active": False, "city": "Moscow", "lat": 55.75, "lon": 37.61,
                    "screen_sec": 6,
                    "cache": {
                        "fetched_at": 1000.0,
                        "data": {
                            "temp": -5.0, "wmo": 71, "is_day": 0, "wind": 3.0,
                            "tmax": -3.0, "tmin": -8.0, "daily": [],
                        },
                    },
                })
                extras.save_events({
                    "active": False, "font": "pixel", "color": "ffb020",
                    "duration": 8, "countdown_lead_min": 10,
                    "items": [dict(NY_BANG), dict(XMAS)],
                })
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [
                        {"type": "clock", "duration": 10},
                        {"type": "weather", "duration": 10},
                        {"type": "events", "duration": 8},
                    ],
                })
                await main.playlist_start()
                target_wall = 1000.0 + 725.0
                seen_steps: set[int] = set()

                # Before 23:50:00 (1000.0 .. 1125.0): rotates clock -> weather -> events
                while env.clock.t < 1000.0 + 123.0:
                    await main._push_weather()
                    await env.step(0.05)
                    seen_steps.add(int(extras.load_playlist()["current"]))
                self.assertEqual(seen_steps, {0, 1, 2})

                # At <= 23:50:00 (<= 600 s left): preempts and locks onto Events continuous countdown -> fireworks
                while env.clock.t < target_wall + 175.0:
                    await main._push_weather()
                    await env.step(0.05)

                cels = [d for d in env.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cels), 1)
                self.assertAlmostEqual(cels[0]["first_visible_at"], target_wall, delta=0.25)
                self.assertEqual(
                    [u for u in env.bridge.uploads if u["start"] > cels[0]["end"] + 1e-6], [],
                    "0 BLE uploads during 00:00:00..00:03:00 fireworks climax in Playlist!",
                )

                # After 00:03:00: Playlist cleanly resumes step 0 (clock)
                while env.clock.t < target_wall + 185.0:
                    await main._push_weather()
                    await env.step(0.05)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertEqual(env.bridge.frozen_early, [])
                self.assertEqual(env.bridge.stage_calls, [])


if __name__ == "__main__":
    unittest.main()

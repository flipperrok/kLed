"""Regression tests for direct Events FSM, 1 Hz PNG countdown, RLE GIFs and AC6951C BLE safety."""
from __future__ import annotations

import asyncio
import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

from app import extras, main

ROOT = Path(__file__).resolve().parent.parent
W, H = extras.W, extras.H
CFG = {"font": "pixel", "color": "ffb020", "duration": 5}
NY = {
    "id": "e1",
    "name": "Новый год",
    "date": "2026-01-01",
    "time": "00:00",
    "icon": "tree",
    "color": "30d0ff",
    "yearly": False,
}
XMAS = {
    "id": "e2",
    "name": "Рождество",
    "date": "2026-01-07",
    "time": "00:00",
    "icon": "star",
    "color": "ff4040",
    "yearly": False,
}
VACATION = {
    "id": "e3",
    "name": "Отпуск",
    "date": "2026-02-15",
    "time": "09:00",
    "icon": "case",
    "color": "40ff80",
    "yearly": False,
}


def _gif_frames(raw: bytes) -> tuple[list[Image.Image], list[int]]:
    im = Image.open(io.BytesIO(raw))
    frames, delays = [], []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        frames.append(im.convert("RGB").copy())
        delays.append(int(im.info.get("duration", 0) or 0))
    return frames, delays


def _base_frames_delays(raw: bytes) -> tuple[list[Image.Image], list[int], int]:
    """Split a panel GIF into logical frames/delays and any trailing anti-wrap hold tail."""
    frames, delays = _gif_frames(raw)
    if (
        len(frames) >= 2
        and delays[-1] <= max(extras.EVENT_LIVE_HOLD_MS, extras.EVENT_ROTATE_HOLD_MS)
        and frames[-1].tobytes() == frames[-2].tobytes()
    ):
        return frames[:-1], delays[:-1], delays[-1]
    return frames, delays, 0


def _same(a: Image.Image, b: Image.Image) -> bool:
    return a.size == b.size and a.tobytes() == b.tobytes()


def _dominant_nonblack(im: Image.Image) -> tuple[int, int, int] | None:
    colors = im.getcolors(W * H) or []
    colors = [(cnt, col) for cnt, col in colors if col != (0, 0, 0)]
    return max(colors)[1] if colors else None


class EventMediaCompactAndHoldTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 12, 30, 12, 0)  # New Year: '1 день', Christmas: '7 дней'

    def test_static_days_gif_rle_merges_to_two_tiny_frames(self):
        cfg8 = dict(CFG, duration=8)
        for days, ev in ((6, XMAS), (7, XMAS), (1, NY)):
            media = extras.build_event_days_screen_media(ev, cfg8, days, False, "ru", hold_tail=True)
            frames, delays = _gif_frames(media["gif"])
            self.assertEqual(len(frames), 2, "static days GIF must merge into 1 frame + 1 hold frame")
            self.assertLess(len(media["gif"]), 700, "RLE static days GIF must be ~430-550 B, not 18 KB")
            self.assertAlmostEqual(sum(delays) / 1000.0, 8.0 + extras.EVENT_ROTATE_HOLD_MS / 1000.0, delta=0.05)
            self.assertTrue(_same(frames[0], extras._event_days_frame(ev, cfg8, days, False, "ru")))
            self.assertTrue(_same(frames[1], frames[0]))

    def test_celebrate_gif_is_compact_infinite_loop_without_hold(self):
        for ev in (NY, XMAS, VACATION):
            media = extras.build_event_celebrate_media(ev, CFG, "ru")
            raw = media["gif"]
            self.assertIn(b"NETSCAPE2.0\x03\x01\x00\x00\x00", raw, "celebrate GIF must loop infinitely")
            self.assertLessEqual(len(raw), 12000, f"{ev['name']} celebrate GIF must stay compact (<12 KB)")
            frames, delays = _gif_frames(raw)
            self.assertGreater(len({fr.tobytes() for fr in frames}), 10)
            self.assertTrue(all(d == media["interval_ms"] for d in delays), "no hold tail on celebrate GIF")

    def test_multi_event_preview_gif_has_only_tiny_antiwrap_hold(self):
        media = extras.build_event_media(NY, CFG, self.now, True, "ru")
        self.assertEqual(media["phase"], "days")
        self.assertEqual(media["days"], 1)
        self.assertLessEqual(len(media["gif"]), 25500)
        frames, delays = _gif_frames(media["gif"])
        self.assertTrue(_same(frames[-1], extras._event_days_frame(NY, CFG, 1, False, "ru")))
        base_ms = round(media["title_s"] * 1000 / extras.EVENT_FRAME_MS) * extras.EVENT_FRAME_MS
        base_ms += media["count_s"] * 1000
        self.assertAlmostEqual(sum(delays), base_ms + extras.EVENT_ROTATE_HOLD_MS, delta=250)
        color = _dominant_nonblack(frames[-1])
        self.assertIsNotNone(color)
        self.assertGreater(color[2], color[0])

    def test_title_hold_is_tiny_and_scrolling_step_stays_50ms(self):
        media = extras.build_event_title_only_media(NY, CFG, True, "ru")
        frames, delays = _gif_frames(media["gif"])
        self.assertLessEqual(len(media["gif"]), 25500)
        self.assertAlmostEqual(sum(delays[:-1]) / 1000.0, extras.event_title_duration(NY, CFG), delta=0.15)
        self.assertEqual(delays[-1], extras.EVENT_LIVE_HOLD_MS)
        lit_delays = [d for fr, d in zip(frames[:-1], delays[:-1]) if fr.getbbox() is not None]
        self.assertTrue(lit_delays)
        self.assertTrue(all(d == extras.EVENT_COUNT_STEP_MS for d in lit_delays))


class _FakeTime:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def time(self) -> float:
        return self.t

    def perf_counter(self) -> float:
        return self.t


class _FakeBridge:
    """AC6951C hardware model: any BLE upload (/image, /gif, /stage) immediately stops
    an active animated GIF decoder. Tracks stage_calls and frozen_early violations."""

    class BridgeError(Exception):
        def __init__(self, status: int = 502, detail: str = "bridge error"):
            super().__init__(detail)
            self.status = status
            self.detail = detail

    def __init__(self, clock: _FakeTime, image_delay: float = 0.2, gif_delay: float = 0.2,
                 show_delay: float = 0.05, connected: bool = True):
        self.clock = clock
        self.image_delay = image_delay
        self.gif_delay = gif_delay
        self.show_delay = show_delay
        self.connected = connected
        self.lock = asyncio.Lock()
        self.calls: list[tuple[str, str, bytes]] = []
        self.timeline: list[dict] = []
        self.uploads: list[dict] = []
        self.displays: list[dict] = []
        self.stage_calls: list[dict] = []
        self.frozen_early: list[dict] = []
        self.active_anim: dict | None = None
        self.allow_user_override: bool = False

    async def status(self) -> dict:
        return {"connected": self.connected, "model": {"width": W, "height": H}}

    def _check_ac6951c_upload_freeze(self, t0: float, path: str, filename: str) -> None:
        anim = self.active_anim
        if anim is None or self.allow_user_override:
            return
        if t0 < anim["expected_end"] - 1e-3:
            self.frozen_early.append({
                "anim_name": anim["name"],
                "started_at": anim["started_at"],
                "expected_end": anim["expected_end"],
                "interrupted_at": t0,
                "by_path": path,
                "by_file": filename,
            })
        # On AC6951C, SEND_FILE stops the active GIF decoder immediately.
        self.active_anim = None

    async def call(self, method: str, path: str, **kw) -> dict:
        async with self.lock:
            t0 = self.clock.t
            up = (kw.get("files") or {}).get("file")
            filename = up[0] if up else ""
            data = up[1] if up else b""
            if path in ("/stage", "/show"):
                self.stage_calls.append({"path": path, "at": t0, "file": filename})
            if path == "/stage":
                self._check_ac6951c_upload_freeze(t0, path, filename)
                kind = str((kw.get("data") or {}).get("kind") or "image")
                self.clock.t += self.image_delay if kind == "image" else self.gif_delay
                entry = {"path": path, "name": filename, "start": t0, "end": self.clock.t, "data": data}
                self.uploads.append(entry)
                self.timeline.append(entry)
                return {"ok": True, "kind": kind, "name": "dyn000001"}
            if path == "/image":
                self._check_ac6951c_upload_freeze(t0, path, filename)
                self.clock.t += self.image_delay
                t1 = self.clock.t
                self.calls.append((path, filename, data))
                entry = {
                    "path": path, "kind": "image", "name": filename,
                    "start": t0, "end": t1, "at": t1, "data": data,
                    "animated": False, "expected_s": 0.0,
                }
                self.uploads.append(entry)
                self.timeline.append(entry)
                self.displays.append(entry)
                return {"ok": True, "fit": "stretch"}
            if path == "/gif":
                self._check_ac6951c_upload_freeze(t0, path, filename)
                self.clock.t += self.gif_delay
                t1 = self.clock.t
                self.calls.append((path, filename, data))
                frames, delays = _gif_frames(data)
                animated = len({fr.tobytes() for fr in frames}) > 1
                if filename == "event_cel.gif":
                    expected_s = sum(delays) / 1000.0
                else:
                    _bf, base_delays, _tail = _base_frames_delays(data)
                    expected_s = sum(base_delays) / 1000.0
                if animated:
                    self.active_anim = {
                        "name": filename,
                        "started_at": t1,
                        "expected_s": expected_s,
                        "expected_end": t1 + expected_s,
                    }
                entry = {
                    "path": path, "kind": "gif", "name": filename,
                    "start": t0, "end": t1, "at": t1, "data": data,
                    "animated": animated, "expected_s": expected_s,
                }
                self.uploads.append(entry)
                self.timeline.append(entry)
                self.displays.append(entry)
                return {"ok": True, "speed": 600}
            return {"ok": True}


class _Scenario:
    """Drives main._push_events with a fake wall clock and AC6951C-modeled fake BLE bridge."""

    def __init__(self, tmp: str, items: list[dict], base_now: datetime,
                 image_delay: float = 0.2, gif_delay: float = 0.2, show_delay: float = 0.05,
                 duration: int = 5, countdown_lead_min: int = 0, lang: str = "ru"):
        self.tmp = tmp
        self.items = items
        self.base_now = base_now
        self.duration = duration
        self.countdown_lead_min = countdown_lead_min
        self.lang = lang
        self.clock = _FakeTime()
        self.bridge = _FakeBridge(
            self.clock, image_delay=image_delay, gif_delay=gif_delay, show_delay=show_delay,
        )
        self.history: list[dict] = []
        self.patchers = []

    @contextlib.contextmanager
    def allow_override(self):
        prev = self.bridge.allow_user_override
        self.bridge.allow_user_override = True
        try:
            yield
        finally:
            self.bridge.allow_user_override = prev

    async def __aenter__(self):
        self.old_data_dir, self.old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
        extras.DATA_DIR = Path(self.tmp)
        extras.EVENTS_FILE = Path(self.tmp) / "events.json"
        main._reset_event_prefetch_cache()
        main._event_gif_upload_s = 0.0
        main._event_small_gif_upload_s = 0.0
        main._event_img_upload_s = 0.0
        main._event_cd_lead = 0.18
        extras.save_events({
            "active": True, "font": "pixel", "color": "ffb020",
            "duration": self.duration, "countdown_lead_min": self.countdown_lead_min,
            "idx": 0, "sub_stage": "title", "shown_at": 0.0,
            "cd_ticks": 0, "last_cd_val": -1, "last_key": "", "last_attempt": 0,
            "items": [dict(e) for e in self.items],
        })
        fake_clock = mock.Mock()
        fake_clock.time.side_effect = self.clock.time
        fake_clock.perf_counter.side_effect = self.clock.perf_counter
        for target in (
            mock.patch.object(main, "time", fake_clock),
            mock.patch.object(
                main, "_now_local",
                lambda: self.base_now + timedelta(seconds=self.clock.t - 1000.0),
            ),
            mock.patch.object(main, "_ui_lang", lambda *a: self.lang),
            mock.patch.object(main, "_splash_active", lambda: False),
            mock.patch.object(main, "bridge", self.bridge),
            mock.patch.object(main, "_event_last_yearly_sync", 0.0),
        ):
            target.start()
            self.patchers.append(target)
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
        for p in reversed(self.patchers):
            p.stop()
        extras.DATA_DIR, extras.EVENTS_FILE = self.old_data_dir, self.old_events_file

    async def settle(self) -> None:
        task = main._event_prefetch_task
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except BaseException:  # noqa: BLE001
                pass

    def _record(self, st: dict) -> None:
        if not st.get("active") or not st.get("last_key"):
            return
        state = (int(st.get("idx") or 0), str(st.get("sub_stage") or ""))
        shown_at = float(st.get("shown_at") or 0.0)
        if not self.history or self.history[-1]["state"] != state or abs(self.history[-1]["shown_at"] - shown_at) > 1e-6:
            self.history.append({
                "state": state,
                "idx": state[0],
                "sub_stage": state[1],
                "shown_at": shown_at,
                "t": self.clock.t,
                "last_key": str(st.get("last_key") or ""),
                "stage_dur": st.get("stage_dur"),
            })

    async def tick_until(self, pred, max_ticks: int = 2000) -> bool:
        for _ in range(max_ticks):
            await main._push_events()
            await self.settle()
            st = extras.load_events()
            self._record(st)
            if pred(st):
                return True
            self.clock.t += 0.05
        return False


CUR = {
    "id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
    "icon": "tree", "color": "30d0ff", "yearly": False,
}
NEXT_SHORT = {
    "id": "e2", "name": "Отпуск", "date": "2026-01-01", "time": "12:00",
    "icon": "case", "color": "ff4040", "yearly": False,
}
NEXT_LONG = {
    "id": "e2", "name": "Долгий праздник", "date": "2026-01-01", "time": "12:00",
    "icon": "star", "color": "ff4040", "yearly": False,
}


def _countdown_boundary(timeline: list[dict]) -> tuple[dict, dict, list[dict]]:
    first_cd = next(i for i, c in enumerate(timeline) if c["name"] == "event_cd.png")
    j = next(i for i in range(first_cd + 1, len(timeline)) if timeline[i]["name"] != "event_cd.png")
    return timeline[j - 1], timeline[j], timeline[j:]


class EventSeamlessDirectRotationTest(unittest.IsolatedAsyncioTestCase):
    def assertSeamless(self, last_cd: dict, first_next: dict, where: str = ""):
        display = first_next["end"] - last_cd["end"]
        extra_gap = display - 1.0
        self.assertGreaterEqual(extra_gap, -0.30, f"{where}: last countdown second cut short ({display:.3f}s)")
        self.assertLessEqual(extra_gap, 0.35, f"{where}: 2s freeze before next event ({display:.3f}s)")

    async def test_two_events_new_year_and_christmas_full_scroll_and_exact_countdown_across_ble_delays(self):
        base_now = datetime(2025, 12, 31, 12, 0)  # NY < 24h (countdown), XMAS = 6 days
        xmas_scroll_s = extras.event_title_duration(XMAS, dict(CFG, duration=8))
        for image_delay, gif_delay in ((0.1, 0.1), (0.18, 0.45), (0.25, 1.0), (0.5, 1.0)):
            with self.subTest(image_delay=image_delay, gif_delay=gif_delay):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(
                        tmp, [NY, XMAS], base_now,
                        image_delay=image_delay, gif_delay=gif_delay, duration=8,
                    ) as sc:
                        # 1) NY scrolling title -> NY 8s 1 Hz PNG countdown -> XMAS scrolling title -> XMAS 6 days -> NY title
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 1 and st.get("sub_stage") == "title"
                        ))
                        last_cd, first_xmas, _ = _countdown_boundary(sc.bridge.timeline)
                        self.assertSeamless(last_cd, first_xmas, f"NY->XMAS ({image_delay},{gif_delay})")
                        cd_before = [c for c in sc.bridge.timeline[:sc.bridge.timeline.index(last_cd) + 1]
                                     if c["name"] == "event_cd.png"]
                        self.assertEqual(len(cd_before), 8, "countdown must show exact N=8 per-second PNGs")

                        # 2) XMAS ("Рождество") MUST scroll 100% to completion (never cut off early on "Ро").
                        xmas_title_shown = float(extras.load_events().get("shown_at") or 0.0)
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 1 and st.get("sub_stage") == "days"
                        ))
                        days_call = sc.bridge.timeline[-1]
                        self.assertEqual(days_call["name"], "event.gif")
                        self.assertLess(len(days_call["data"]), 700, "static days GIF must be compact RLE")
                        self.assertGreaterEqual(
                            days_call["start"] - xmas_title_shown,
                            xmas_scroll_s - 1e-3,
                            "Christmas title upload started before full scroll finished!",
                        )

                        # 3) Rotate back to NY title cleanly.
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 0 and st.get("sub_stage") == "title",
                            max_ticks=1500,
                        ))
                        self.assertEqual(sc.bridge.stage_calls, [], "POST /stage must never be used")
                        self.assertEqual(sc.bridge.frozen_early, [], "no animated GIF may be interrupted by BLE")

    async def test_three_events_rotation_ru_and_en_no_freezes(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        for lang, expected_xmas_days in (("ru", 6), ("en", 6)):
            with self.subTest(lang=lang):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(
                        tmp, [NY, XMAS, VACATION], base_now,
                        image_delay=0.2, gif_delay=0.6, duration=5, lang=lang,
                    ) as sc:
                        # Drive through all 3 events and back to event 0.
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 2 and st.get("sub_stage") == "days",
                            max_ticks=2500,
                        ))
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 0 and st.get("sub_stage") == "title"
                            and len(sc.history) >= 6,
                            max_ticks=2500,
                        ))
                        visited = [h["state"] for h in sc.history]
                        for expected_state in ((0, "title"), (0, "count"), (1, "title"),
                                               (1, "days"), (2, "title"), (2, "days")):
                            self.assertIn(expected_state, visited)
                        # Verify language rendering on Christmas days screen.
                        days_gifs = [d for d in sc.bridge.displays if d["name"] == "event.gif"]
                        self.assertGreaterEqual(len(days_gifs), 2)
                        xmas_frames, _ = _gif_frames(days_gifs[0]["data"])
                        self.assertTrue(_same(
                            xmas_frames[-1],
                            extras._event_days_frame(XMAS, dict(CFG, duration=5), expected_xmas_days, False, lang),
                        ))
                        self.assertEqual(sc.bridge.stage_calls, [])
                        self.assertEqual(sc.bridge.frozen_early, [])

    async def test_prefetch_cache_avoids_render_at_switch_with_zero_ble_traffic(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [CUR, NEXT_SHORT], datetime(2025, 12, 31, 13, 0)) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 0 and st.get("sub_stage") == "count"
                    and int(st.get("cd_ticks") or 0) >= 4
                ))
                await sc.settle()
                st = extras.load_events()
                items = extras.sorted_events(st["items"], main._now_local())
                spec = main._event_media_spec(st, items, 0, main._now_local(), "ru")
                key = main._event_spec_cache_key(spec)
                self.assertIn(key, main._event_media_cache, "next event media must be pre-rendered in RAM")
                self.assertEqual(sc.bridge.stage_calls, [], "RAM prefetch must produce 0 BLE /stage traffic")
                with mock.patch.object(main, "_build_event_media_sync",
                                       side_effect=AssertionError("rendered on BLE switch path")):
                    self.assertTrue(await sc.tick_until(
                        lambda st2: st2.get("idx") == 1 and st2.get("sub_stage") == "title"
                    ))
                last_cd, first_next, _ = _countdown_boundary(sc.bridge.timeline)
                self.assertSeamless(last_cd, first_next, "RAM cache hit")

    async def test_celebrate_climax_has_zero_ble_uploads_then_rotates_after_180s_when_multi(self):
        # 2 events: NY reaches 00:00:00 -> during 0..180 s climax ZERO BLE uploads touch panel;
        # after 180 s (multi-event) fireworks finish and rotate to XMAS without freezing.
        base_now = datetime(2025, 12, 31, 23, 59, 56)  # 4 s before New Year
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [CUR, XMAS], base_now,
                image_delay=0.2, gif_delay=0.4, duration=8, countdown_lead_min=10,
            ) as sc:
                target_at = sc.clock.t + 4.0
                # Run until 175 s INTO fireworks (inside 180 s climax window).
                while sc.clock.t < target_at + 175.0:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.1
                cel_calls = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cel_calls), 1, "event_cel.gif must be uploaded once at 00:00:00")
                cel_at = cel_calls[0]["at"]
                self.assertAlmostEqual(cel_at, target_at, delta=0.35)
                after_cel = [u for u in sc.bridge.uploads if u["start"] > cel_at + 1e-6]
                self.assertEqual(after_cel, [], "ZERO BLE uploads allowed during 3-minute fireworks climax!")

                # Advance past 180 s climax -> now multi-event rotation resumes cleanly to XMAS.
                while sc.clock.t < target_at + 185.0:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.1
                self.assertIn((1, "title"), [h["state"] for h in sc.history])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])

    async def test_events_api_duration_5_to_60_default_8_and_preview(self):
        base_now = datetime(2025, 12, 31, 12, 0)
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
                        self.assertEqual(r.json()["state"]["duration"], 8)
                        self.assertEqual(r.json()["state"]["countdown_lead_min"], 10)
                        for raw_dur, expected in ((3, 5), (5, 5), (8, 8), (60, 60), (95, 60), ("bad", 8)):
                            rp = await client.put("/api/events", json={"duration": raw_dur, "items": [NY, XMAS]})
                            self.assertEqual(rp.status_code, 200)
                            self.assertEqual(rp.json()["state"]["duration"], expected)
                        r0 = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        self.assertEqual(r0.status_code, 200)
                        self.assertEqual(r0.headers["content-type"], "image/gif")
                        self.assertLessEqual(len(r0.content), 25500)
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file


class BridgeDirectSlotRotationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bridge import bridge as b
        self.b = b
        self.old_pj, self.old_found, self.old_lock = b.panel.pj, b.panel.found, b.panel.lock
        self.pj = _DirectPanel()
        b.panel.pj = self.pj
        b.panel.found = type("F", (), {"model": type("M", (), {"width": W, "height": H})(),
                                       "name": "P0AE", "address": "a4:00:00:00:00:01"})()
        b.panel.lock = asyncio.Lock()
        b._reset_slot_state()

    async def asyncTearDown(self):
        self.b.panel.pj, self.b.panel.found, self.b.panel.lock = self.old_pj, self.old_found, self.old_lock
        self.b._reset_slot_state()

    async def test_direct_image_and_gif_rotate_four_slots_without_collision(self):
        from starlette.datastructures import Headers, UploadFile
        png = extras._encode_png(extras.render_event_countdown_frame(NY, CFG, 42))
        img_names = []
        for _ in range(5):
            up = UploadFile(file=io.BytesIO(png), filename="event_cd.png", headers=Headers({}))
            await self.b.image(file=up, fit="stretch")
            img_names.append(self.pj.img_calls[-1][0])
        self.assertEqual(img_names, ["img000001", "img000002", "img000003", "img000004", "img000001"])

        gif = extras.build_event_days_screen_media(XMAS, CFG, 7, False, "ru")["gif"]
        gif_names = []
        for _ in range(5):
            up = UploadFile(file=io.BytesIO(gif), filename="event.gif", headers=Headers({}))
            res = await self.b.gif(file=up, speed=600, raw=True)
            gif_names.append(res["name"])
        self.assertEqual(gif_names, ["dyn000001", "dyn000002", "dyn000003", "dyn000004", "dyn000001"])
        self.assertEqual([c[0] for c in self.pj.gif_calls], gif_names)


class _DirectPanel:
    def __init__(self):
        self.model = type("M", (), {"width": W, "height": H})()
        self.img_calls: list[tuple[str, bytes]] = []
        self.gif_calls: list[tuple[str, int, bytes]] = []

    async def show_png(self, png: bytes, name: str | None = None) -> None:
        self.img_calls.append((name or "", png))

    async def show_gif(self, gif: bytes, speed: int = 600, name: str | None = None) -> None:
        self.gif_calls.append((name or "", speed, gif))


if __name__ == "__main__":
    unittest.main()

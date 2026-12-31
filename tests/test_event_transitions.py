"""Regression tests for smooth transitions between event informers."""
from __future__ import annotations

import asyncio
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


def _gif_frames(raw: bytes) -> tuple[list[Image.Image], list[int]]:
    im = Image.open(io.BytesIO(raw))
    frames, delays = [], []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        frames.append(im.convert("RGB").copy())
        delays.append(int(im.info.get("duration", 0) or 0))
    return frames, delays


def _same(a: Image.Image, b: Image.Image) -> bool:
    return a.size == b.size and a.tobytes() == b.tobytes()


def _dominant_nonblack(im: Image.Image) -> tuple[int, int, int] | None:
    colors = im.getcolors(W * H) or []
    colors = [(cnt, col) for cnt, col in colors if col != (0, 0, 0)]
    return max(colors)[1] if colors else None


class EventDaysTransitionTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 12, 30, 12, 0)  # New Year: '1 день', Christmas: '7 дней'

    def test_multi_event_days_gif_holds_last_frame_for_upload(self):
        media = extras.build_event_media(NY, CFG, self.now, True, "ru")
        self.assertEqual(media["phase"], "days")
        self.assertEqual(media["days"], 1)
        self.assertLessEqual(len(media["gif"]), 25500, "panel GIF must fit the 28 KiB slot")

        frames, delays = _gif_frames(media["gif"])
        days_frame = extras._event_days_frame(NY, CFG, 1, False, "ru")
        self.assertTrue(_same(frames[-1], days_frame))
        base_ms = round(media["title_s"] * 1000 / extras.EVENT_FRAME_MS) * extras.EVENT_FRAME_MS
        base_ms += media["count_s"] * 1000
        self.assertAlmostEqual(sum(delays), base_ms + extras.EVENT_ROTATE_HOLD_MS, delta=250)
        self.assertGreaterEqual(sum(d for d in delays if d > 200), extras.EVENT_ROTATE_HOLD_MS)
        # The hold frames keep showing the icon + term for the whole next-event upload,
        # so the GIF cannot wrap back to frame 0 (the lone "Н") during a BLE upload.
        self.assertGreaterEqual(sum(d for d in delays if d > 200), 3000)

        color = _dominant_nonblack(frames[-1])
        self.assertIsNotNone(color)
        self.assertGreater(color[2], color[0], "New Year frame must stay blue")

    def test_next_event_gif_uses_its_own_color_and_hold(self):
        media = extras.build_event_media(XMAS, CFG, self.now, True, "ru")
        self.assertEqual(media["days"], 7)
        self.assertLessEqual(len(media["gif"]), 25500)
        frames, delays = _gif_frames(media["gif"])
        self.assertTrue(_same(frames[-1], extras._event_days_frame(XMAS, CFG, 7, False, "ru")))
        self.assertGreaterEqual(sum(d for d in delays if d > 200), extras.EVENT_ROTATE_HOLD_MS)
        color = _dominant_nonblack(frames[-1])
        self.assertIsNotNone(color)
        self.assertGreater(color[0], color[2], "Christmas frame must be red")

    def test_single_event_preview_gif_loops_without_hold(self):
        media = extras.build_event_media(NY, CFG, self.now, False, "ru")
        _, delays = _gif_frames(media["gif"])
        self.assertTrue(all(d <= 200 for d in delays))
        expected = extras.event_title_duration(NY, CFG) + 5.0
        self.assertAlmostEqual(media["total_s"], expected, delta=0.15)


class EventLiveCountdownTransitionTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 12, 31, 12, 0)  # New Year < 24 h (live countdown)

    def test_title_only_gif_holds_before_countdown_png(self):
        media = extras.build_event_title_only_media(NY, CFG, True, "ru")
        frames, delays = _gif_frames(media["gif"])
        self.assertLessEqual(len(media["gif"]), 25500)
        self.assertAlmostEqual(sum(delays[:-2]) / 1000.0, extras.event_title_duration(NY, CFG), delta=0.15)
        self.assertGreaterEqual(sum(delays[-2:]), extras.EVENT_LIVE_HOLD_MS)
        # Last held frame is the final scroll frame; it is kept until the first PNG arrives.
        self.assertTrue(_same(frames[-1], frames[-3]))

    def test_short_title_only_gif_holds_lit_title(self):
        ev = dict(NY, name="Отпуск")
        media = extras.build_event_title_only_media(ev, CFG, True, "ru")
        frames, delays = _gif_frames(media["gif"])
        self.assertTrue(_same(frames[-1], extras.render_event_title_frame(ev, CFG)))
        self.assertGreaterEqual(sum(delays[-2:]), extras.EVENT_LIVE_HOLD_MS)
        self.assertIsNotNone(_dominant_nonblack(frames[-1]))

    def test_countdown_preview_starts_with_title_and_keeps_event_color(self):
        media = extras.build_event_media(NY, CFG, self.now, False, "ru")
        self.assertEqual(media["phase"], "countdown")
        frames, _ = _gif_frames(media["gif"])
        self.assertIsNone(_dominant_nonblack(frames[0]))  # long title scroll enters from the right
        visible = [fr for fr in frames[:20] if _dominant_nonblack(fr) is not None]
        self.assertTrue(visible)
        color = _dominant_nonblack(visible[0])
        self.assertGreater(color[2], color[0])
        self.assertTrue(_same(frames[-1], extras.render_event_countdown_frame(
            NY, CFG, extras.event_phase(NY, self.now)[1] - 4)))
        self.assertLessEqual(len(media["gif"]), 25500)


class _FakeTime:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def time(self) -> float:
        return self.t

    def perf_counter(self) -> float:
        return self.t


class _FakeBridge:
    class BridgeError(Exception):
        pass

    def __init__(self, clock: _FakeTime, image_delay: float = 0.18, gif_delay: float = 1.0):
        self.clock = clock
        self.image_delay = image_delay
        self.gif_delay = gif_delay
        self.calls: list[tuple[str, str, bytes]] = []
        self.timeline: list[dict] = []

    async def status(self) -> dict:
        return {"connected": True, "model": {"width": W, "height": H}}

    async def call(self, method: str, path: str, **kw) -> dict:
        upload = kw.get("files", {}).get("file")
        data = upload[1] if upload else b""
        name = upload[0] if upload else ""
        t0 = self.clock.t
        self.calls.append((path, name, data))
        self.clock.t += self.image_delay if path == "/image" else self.gif_delay
        self.timeline.append({"path": path, "name": name, "start": t0, "end": self.clock.t, "data": data})
        return {"ok": True}


class EventFlowRotationTest(unittest.IsolatedAsyncioTestCase):
    async def test_rotation_to_countdown_event_uses_live_title_not_preview_gif(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_data_dir, old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            fake_time = _FakeTime()
            fake_bridge = _FakeBridge(fake_time)
            base_now = datetime(2025, 12, 31, 12, 0)
            try:
                main._event_media_cache.clear()
                main._event_gif_upload_s = 0.0
                main._event_img_upload_s = 0.0
                main._event_prefetch_task = None
                main._event_prefetch_key = ""
                extras.save_events({
                    "active": True, "font": "pixel", "color": "ffb020", "duration": 5, "idx": 1,
                    "sub_stage": "title", "shown_at": 0.0, "cd_ticks": 0, "last_cd_val": -1,
                    "last_key": "", "last_attempt": 0, "items": [NY, XMAS],
                })
                fake_clock = mock.Mock()
                fake_clock.time.side_effect = fake_time.time
                fake_clock.perf_counter.side_effect = fake_time.perf_counter
                with mock.patch.object(main, "time", fake_clock), \
                        mock.patch.object(main, "_now_local", lambda: base_now + timedelta(seconds=fake_time.t - 1000.0)), \
                        mock.patch.object(main, "_ui_lang", lambda *a: "ru"), \
                        mock.patch.object(main, "_splash_active", lambda: False), \
                        mock.patch.object(main, "bridge", fake_bridge), \
                        mock.patch.object(main, "_event_last_yearly_sync", 0.0), \
                        mock.patch.object(main, "_event_cd_lead", 0.0):
                    # Start on Christmas (idx 1, days away): strict FSM starts with its own
                    # full-exit title GIF, then (after the full scroll) the days screen.
                    await main._push_events(force=True)
                    # Starting a scrolling title sends its first frame as a PNG lead
                    # calibration, then uploads the full title GIF.
                    self.assertEqual([(c[0], c[1]) for c in fake_bridge.calls],
                                     [("/image", "event_first.png"), ("/gif", "event_title.gif")])
                    frames, _ = _gif_frames(fake_bridge.calls[1][2])
                    colors = [c for c in (_dominant_nonblack(fr) for fr in frames) if c]
                    self.assertTrue(colors)
                    self.assertTrue(all(c[0] > c[2] for c in colors), "Christmas title must be red")

                    # Wait the complete Christmas title scroll, then the days screen lands.
                    shown = float(extras.load_events().get("shown_at") or 0.0)
                    fake_time.t = shown + extras.event_title_duration(XMAS, CFG) + 0.05
                    await main._push_events()
                    self.assertGreaterEqual(len(fake_bridge.calls), 2)
                    self.assertEqual(fake_bridge.calls[-1][0], "/gif")
                    self.assertEqual(fake_bridge.calls[-1][1], "event.gif")

                    # The next event is New Year (< 24 h): its screen must be the live
                    # countdown title GIF (blue), not a pre-rendered combined preview GIF.
                    for _ in range(400):
                        await main._push_events()
                        st = extras.load_events()
                        if st.get("idx") == 0 and st.get("sub_stage") == "title":
                            break
                        fake_time.t += 0.05
                    st = extras.load_events()
                    self.assertEqual((st.get("idx"), st.get("sub_stage")), (0, "title"))
                    title_gifs = [c for c in fake_bridge.timeline if c["path"] == "/gif" and c["name"] == "event_title.gif"]
                    self.assertGreaterEqual(len(title_gifs), 2)
                    ny_frames, _ = _gif_frames(title_gifs[-1]["data"])
                    ny_colors = [c for c in (_dominant_nonblack(fr) for fr in ny_frames) if c]
                    self.assertTrue(ny_colors)
                    self.assertTrue(all(c[2] > c[0] for c in ny_colors), "New Year title must be blue")
            finally:
                task = main._event_prefetch_task
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:  # noqa: BLE001
                        pass
                main._event_prefetch_task = None
                main._event_prefetch_key = ""
                main._event_media_cache.clear()
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file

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
XMAS_DAYS = dict(XMAS, date="2026-01-07", time="00:00")


class _Scenario:
    """Drives main._push_events with a fake wall clock and fake BLE bridge."""

    def __init__(self, tmp: str, items: list[dict], base_now: datetime,
                 image_delay: float = 0.2, gif_delay: float = 0.2, duration: int = 5):
        self.tmp = tmp
        self.items = items
        self.base_now = base_now
        self.duration = duration
        self.clock = _FakeTime()
        self.bridge = _FakeBridge(self.clock, image_delay=image_delay, gif_delay=gif_delay)
        self.patchers = []

    async def __aenter__(self):
        self.old_data_dir, self.old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
        extras.DATA_DIR = Path(self.tmp)
        extras.EVENTS_FILE = Path(self.tmp) / "events.json"
        main._event_media_cache.clear()
        main._event_gif_upload_s = 0.0
        main._event_img_upload_s = 0.0
        main._event_prefetch_task = None
        main._event_prefetch_key = ""
        main._event_cd_lead = 0.18
        extras.save_events({
            "active": True, "font": "pixel", "color": "ffb020", "duration": self.duration, "idx": 0,
            "sub_stage": "title", "shown_at": 0.0, "cd_ticks": 0, "last_cd_val": -1,
            "last_key": "", "last_attempt": 0, "items": [dict(e) for e in self.items],
        })
        fake_clock = mock.Mock()
        fake_clock.time.side_effect = self.clock.time
        fake_clock.perf_counter.side_effect = self.clock.perf_counter
        for target, attr in (
            (mock.patch.object(main, "time", fake_clock), "time"),
            (mock.patch.object(main, "_now_local",
                               lambda: self.base_now + timedelta(seconds=self.clock.t - 1000.0)), "now"),
            (mock.patch.object(main, "_ui_lang", lambda *a: "ru"), "lang"),
            (mock.patch.object(main, "_splash_active", lambda: False), "splash"),
            (mock.patch.object(main, "bridge", self.bridge), "bridge"),
            (mock.patch.object(main, "_event_last_yearly_sync", 0.0), "sync"),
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
        main._event_prefetch_task = None
        main._event_prefetch_key = ""
        main._event_media_cache.clear()
        for p in reversed(self.patchers):
            p.stop()
        extras.DATA_DIR, extras.EVENTS_FILE = self.old_data_dir, self.old_events_file

    async def tick_until(self, pred, max_ticks: int = 1200) -> bool:
        for _ in range(max_ticks):
            await main._push_events()
            if pred(extras.load_events()):
                return True
            self.clock.t += 0.05
        return False


def _countdown_boundary(timeline: list[dict]) -> tuple[dict, dict, list[dict]]:
    """Return (last countdown frame, first next-event media call, calls after it)."""
    first_cd = next(i for i, c in enumerate(timeline) if c["name"] == "event_cd.png")
    j = next(i for i in range(first_cd + 1, len(timeline)) if timeline[i]["name"] != "event_cd.png")
    return timeline[j - 1], timeline[j], timeline[j:]


class EventSeamlessTransitionTest(unittest.IsolatedAsyncioTestCase):
    def assertSeamless(self, last_cd: dict, first_next: dict, where: str = ""):
        # The final HH:MM:SS frame normally lives exactly one second. The extra gap before
        # the next informer appears must be small (no ~2 s freeze) and it must not be cut early.
        display = first_next["end"] - last_cd["end"]
        extra_gap = display - 1.0
        self.assertGreaterEqual(extra_gap, -0.30, f"{where}: last countdown second cut short ({display:.3f}s)")
        self.assertLessEqual(extra_gap, 0.30, f"{where}: pause before next event ({display:.3f}s)")
        self.assertLess(first_next["end"] - last_cd["end"], 1.35, where)

    async def test_countdown_rotation_to_short_title_png_is_seamless(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [CUR, NEXT_SHORT], datetime(2025, 12, 31, 13, 0)) as sc:
                ok = await sc.tick_until(
                    lambda st: st.get("idx") == 1 and st.get("sub_stage") == "title")
                self.assertTrue(ok, "rotation to next short title did not happen")
                last_cd, first_next, after = _countdown_boundary(sc.bridge.timeline)
                self.assertEqual(first_next["path"], "/image")
                self.assertEqual(first_next["name"], "event_title.png")
                self.assertSeamless(last_cd, first_next, "short title PNG")
                # Current title (short) was PNG too: no GIF should be needed in this rotation.
                self.assertFalse(any(c["path"] == "/gif" for c in sc.bridge.timeline))
                # The PNG bytes are the prefetched title of the NEW event (Отпуск), not the old one.
                png = Image.open(io.BytesIO(first_next["data"])).convert("RGB")
                expected = extras.render_event_title_frame(NEXT_SHORT, CFG)
                self.assertTrue(_same(png, expected))
                # Continue into the new event's live countdown (title -> count).
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 1 and st.get("sub_stage") == "count"))
                st = extras.load_events()
                self.assertTrue(str(st.get("last_key", "")).startswith("cd:1:e2:"))
                self.assertTrue(any(c["name"] == "event_cd.png" for c in sc.bridge.timeline[sc.bridge.timeline.index(first_next):]))

    async def test_prefetch_cache_avoids_render_at_switch_and_key_tracks_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [CUR, NEXT_SHORT], datetime(2025, 12, 31, 13, 0)) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 0 and st.get("sub_stage") == "count"
                    and int(st.get("cd_ticks") or 0) >= 5))
                task = main._event_prefetch_task
                if task is not None and not task.done():
                    await asyncio.shield(task)
                st = extras.load_events()
                items = extras.sorted_events(st["items"], main._now_local())
                spec = main._event_media_spec(st, items, 0, main._now_local(), "ru")
                key = main._event_spec_cache_key(spec)
                self.assertIn(key, main._event_media_cache, "next event media must be prefetched")
                # Cache key must change with every visual/config input.
                changed = [
                    dict(spec, cfg=dict(spec["cfg"], color="00ff00")),
                    dict(spec, cfg=dict(spec["cfg"], font="pixel_thin")),
                    dict(spec, cfg=dict(spec["cfg"], duration=10)),
                    dict(spec, lang="en"),
                    dict(spec, ev=dict(spec["ev"], name="Другое")),
                    dict(spec, ev=dict(spec["ev"], color="ffffff")),
                ]
                for variant in changed:
                    self.assertNotEqual(main._event_spec_cache_key(variant), key)
                # At the switch no rendering/building is allowed: ready bytes come from cache.
                with mock.patch.object(main, "_build_event_media_sync",
                                       side_effect=AssertionError("rendered at switch")):
                    self.assertTrue(await sc.tick_until(
                        lambda st2: st2.get("idx") == 1 and st2.get("sub_stage") == "title"))
                last_cd, first_next, _ = _countdown_boundary(sc.bridge.timeline)
                self.assertSeamless(last_cd, first_next, "cache hit at switch")

    async def test_countdown_rotation_to_long_scroll_title_gif(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [CUR, NEXT_LONG], datetime(2025, 12, 31, 13, 0)) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 1 and st.get("sub_stage") == "title"))
                last_cd, first_next, after = _countdown_boundary(sc.bridge.timeline)
                self.assertSeamless(last_cd, first_next, "long scroll GIF")
                # The first GIF upload is bridged by a first-frame PNG; the scroll GIF itself
                # must be built for the NEW long title with a proper hold tail.
                gif_call = next(c for c in after if c["path"] == "/gif" and c["name"] == "event_title.gif")
                frames, delays = _gif_frames(gif_call["data"])
                self.assertLessEqual(len(gif_call["data"]), 25500)
                self.assertGreater(len({fr.tobytes() for fr in frames[:-2]}), 1, "title must scroll")
                self.assertGreaterEqual(sum(delays[-2:]), extras.EVENT_LIVE_HOLD_MS)
                self.assertTrue(_same(frames[-1], frames[-3]))
                # If a first-frame PNG preceded the GIF, it must equal GIF frame 0.
                if first_next["name"] == "event_first.png":
                    first_png = Image.open(io.BytesIO(first_next["data"])).convert("RGB")
                    self.assertTrue(_same(first_png, frames[0]))
                # Title must run for the NEW title's full duration (long scroll > old 5 s), then count.
                shown_at = float(extras.load_events().get("shown_at") or 0.0)
                switched_at = None
                for _ in range(1200):
                    await main._push_events()
                    st = extras.load_events()
                    if st.get("idx") == 1 and st.get("sub_stage") == "count":
                        switched_at = sc.clock.t
                        break
                    sc.clock.t += 0.05
                self.assertIsNotNone(switched_at, "new countdown never started")
                self.assertGreaterEqual(
                    switched_at - shown_at,
                    extras.event_title_duration(NEXT_LONG, CFG) - 0.25,
                    "title_scrolls/title_s must be computed for the NEW event")

    async def test_countdown_rotation_to_days_gif_with_ble_delay(self):
        base_now = datetime(2025, 12, 31, 13, 0)
        days_expected = extras.event_phase(XMAS_DAYS, base_now)[1]
        for image_delay, gif_delay in ((0.1, 0.1), (0.3, 0.3), (0.5, 0.5), (0.18, 1.0), (1.0, 1.0), (0.3, 1.0)):
            with self.subTest(image_delay=image_delay, gif_delay=gif_delay):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, [CUR, XMAS_DAYS], base_now,
                                         image_delay=image_delay, gif_delay=gif_delay) as sc:
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 1 and st.get("sub_stage") == "days"))
                        last_cd, first_next, after = _countdown_boundary(sc.bridge.timeline)
                        self.assertSeamless(last_cd, first_next, "days GIF")
                        # The current countdown went title PNG -> 5 per-second PNGs -> next days GIF.
                        before = sc.bridge.timeline[:sc.bridge.timeline.index(last_cd) + 1]
                        self.assertEqual(sum(1 for c in before if c["name"] == "event_cd.png"), 5)
                        self.assertGreaterEqual(len([c for c in before if c["name"] == "event_title.png"]), 1)
                        gif_call = next(c for c in after if c["path"] == "/gif" and c["name"] == "event.gif")
                        frames, delays = _gif_frames(gif_call["data"])
                        self.assertLessEqual(len(gif_call["data"]), 25500)
                        self.assertTrue(_same(frames[-1], extras._event_days_frame(
                            XMAS_DAYS, CFG, days_expected, False, "ru")))
                        self.assertGreaterEqual(
                            sum(d for d in delays if d > 200), extras.EVENT_ROTATE_HOLD_MS)
                        color = _dominant_nonblack(frames[-1])
                        self.assertIsNotNone(color)
                        self.assertGreater(color[0], color[2], "Christmas frame must stay red")
                        st = extras.load_events()
                        self.assertTrue(str(st.get("last_key", "")).startswith("1|True|"))
                        self.assertEqual(st.get("idx"), 1)

    async def test_events_api_and_preview_real_flow(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            old_data_dir, old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            try:
                extras.save_events({"active": True, "font": "pixel", "color": "ffb020", "duration": 5, "items": []})
                with mock.patch.object(main, "_now_local", lambda: base_now):
                    transport = httpx.ASGITransport(app=main.app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        r = await client.put("/api/events", json={
                            "font": "pixel", "color": "ffb020", "duration": 5,
                            "items": [NY, XMAS],
                        })
                        self.assertEqual(r.status_code, 200)
                        r = await client.get("/api/events")
                        self.assertEqual(r.status_code, 200)
                        data = r.json()
                        self.assertTrue(data["active"])
                        phases = [(it["id"], it["phase"]) for it in data["state"]["items"]]
                        self.assertEqual(phases, [("e1", "countdown"), ("e2", "days")])
                        self.assertAlmostEqual(data["state"]["items"][0]["seconds_left"], 12 * 3600, delta=2)
                        self.assertEqual(data["state"]["items"][1]["days"], 6)

                        r0 = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        self.assertEqual(r0.status_code, 200)
                        self.assertEqual(r0.headers["content-type"], "image/gif")
                        frames0, _ = _gif_frames(r0.content)
                        self.assertLessEqual(len(r0.content), 25500)
                        val0 = extras.event_phase(dict(NY, id="e1"), base_now)[1]
                        self.assertEqual(frames0[-1].tobytes(), extras.render_event_countdown_frame(
                            dict(NY, id="e1"), dict(CFG), val0 - 4).tobytes())

                        r1 = await client.get("/api/events/preview", params={"index": 1, "lang": "ru"})
                        self.assertEqual(r1.status_code, 200)
                        frames1, delays1 = _gif_frames(r1.content)
                        self.assertTrue(_same(frames1[-1], extras._event_days_frame(
                            XMAS, CFG, 6, False, "ru")))
                        # Preview is a single-event loop (no rotation hold frames).
                        self.assertTrue(all(d <= 200 for d in delays1))
                        color = _dominant_nonblack(frames1[-1])
                        self.assertIsNotNone(color)
                        self.assertGreater(color[0], color[2])
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file



class EventStrictFsmTest(unittest.IsolatedAsyncioTestCase):
    async def _drive(self, sc, seconds: float, seen=None):
        end = sc.clock.t + seconds
        while sc.clock.t < end:
            await main._push_events()
            if seen is not None:
                seen(sc.clock.t, extras.load_events())
            sc.clock.t += 0.05

    async def test_countdown_screen_ticks_exactly_n_times_per_second(self):
        base_now = datetime(2025, 12, 31, 13, 0)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [CUR, NEXT_SHORT], base_now, duration=8) as sc:
                ticks = {}
                done = False
                for _ in range(1000):
                    await main._push_events()
                    st = extras.load_events()
                    if st.get("idx") == 0 and st.get("sub_stage") == "count":
                        ticks[int(st.get("cd_ticks") or 0)] = int(st.get("last_cd_val") if st.get("last_cd_val") is not None else -1)
                    if st.get("idx") == 1 and st.get("sub_stage") == "title":
                        done = True
                        break
                    sc.clock.t += 0.05
                self.assertTrue(done, "countdown did not rotate to the next event")
                self.assertEqual(sorted(ticks), list(range(1, 9)), "exactly N=8 countdown ticks")
                vals = [ticks[k] for k in range(1, 9)]
                for a, b in zip(vals, vals[1:]):
                    self.assertEqual(a - b, 1, f"countdown values must tick by 1: {vals}")
                calls = sc.bridge.timeline
                title0 = calls[0]
                self.assertEqual((title0["path"], title0["name"]), ("/image", "event_title.png"))
                next_title_i = next(i for i, c in enumerate(calls) if i > 0 and c["name"] == "event_title.png")
                count_calls = [c for c in calls[1:next_title_i] if c["name"] == "event_cd.png"]
                self.assertEqual(len(count_calls), 8)
                # Short title is static for the configured screen interval (8 s), not EVENT_MIN.
                self.assertAlmostEqual(count_calls[0]["end"] - title0["end"], 8.0, delta=0.15)
                for a, b in zip(count_calls, count_calls[1:]):
                    self.assertAlmostEqual(b["end"] - a["end"], 1.0, delta=0.15, msg="seconds must tick every 1.0 s without pauses")
                next_title = calls[next_title_i]
                self.assertAlmostEqual(next_title["end"] - count_calls[-1]["end"], 1.0, delta=0.15)
                self.assertAlmostEqual(next_title["end"] - count_calls[0]["end"], 8.0, delta=0.15,
                                       msg="countdown screen must live exactly N seconds")
                self.assertGreaterEqual(next_title["end"] - count_calls[0]["end"], 7.85, "must not switch early")

    async def test_christmas_title_scroll_not_interrupted(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [XMAS], base_now, duration=5) as sc:
                days_call = None
                for _ in range(400):
                    await main._push_events()
                    days_call = next((c for c in sc.bridge.timeline if c["name"] == "event.gif"), None)
                    if days_call is not None:
                        break
                    sc.clock.t += 0.05
                self.assertIsNotNone(days_call, "days screen never started")
                title_call = next(c for c in sc.bridge.timeline
                                  if c["path"] == "/gif" and c["name"] == "event_title.gif")
                self.assertEqual((title_call["path"], title_call["name"]), ("/gif", "event_title.gif"))
                title_dur = extras.event_title_duration(XMAS, CFG)
                self.assertAlmostEqual(title_dur, (64 + extras.event_title_mask(CFG, "Рождество").width + 4) / 20.0, places=6)
                # The days screen lands only after the complete right-to-left exit.
                self.assertAlmostEqual(days_call["end"] - title_call["end"], title_dur, delta=0.2)
                self.assertGreaterEqual(days_call["end"] - title_call["end"], title_dur - 0.15)
                frames, delays = _gif_frames(title_call["data"])
                self.assertIsNone(frames[0].getbbox())
                self.assertIsNone(frames[-1].getbbox())
                base_ms = sum(d for d in delays if d <= 200)
                self.assertAlmostEqual(base_ms / 1000.0, title_dur, delta=0.05,
                                       msg="GIF scroll must cover the full travel and hold the final blank frame")

    async def test_days_scroll_screen_finishes_full_exit_before_switch(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        event = dict(NEXT_SHORT, id="e21", name="Отпуск", date="2026-01-21", time="12:00")
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [event], base_now, duration=5) as sc:
                days_call = None
                next_title = None
                for _ in range(600):
                    await main._push_events()
                    tl = sc.bridge.timeline
                    if days_call is None:
                        days_call = next((c for c in tl if c["name"] == "event.gif"), None)
                    if days_call is not None:
                        idx_d = tl.index(days_call)
                        nxt = next((c for c in tl[idx_d + 1:] if c["name"] == "event_title.png"), None)
                        if nxt is not None:
                            next_title = nxt
                            break
                    sc.clock.t += 0.05
                self.assertIsNotNone(days_call)
                self.assertIsNotNone(next_title)
                cfg = {"font": "pixel", "color": "ffb020", "duration": 5}
                screen_s = extras.event_days_screen_duration(event, cfg, 21, False, "ru")
                scroll_s = extras.event_days_scroll_duration(event, cfg, 21, False, "ru")
                self.assertGreaterEqual(screen_s, scroll_s)
                self.assertAlmostEqual(next_title["end"] - days_call["end"], screen_s, delta=0.2)
                self.assertGreaterEqual(next_title["end"] - days_call["end"], scroll_s - 0.15,
                                        "days marquee must reach full disappearance before switching")

    async def test_more_than_two_events_rotate_all_screens(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        events = [
            dict(NEXT_SHORT, id="e0", name="НГ", date="2026-01-05", time="00:00"),
            dict(NEXT_SHORT, id="e1", name="Отпуск", date="2026-01-06", time="00:00"),
            dict(NEXT_SHORT, id="e2", name="Старт", date="2026-01-07", time="00:00"),
            dict(NEXT_SHORT, id="e3", name="Финиш", date="2026-01-08", time="00:00"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, events, base_now, duration=5) as sc:
                transitions = []
                last = None

                def watch(_t, st):
                    nonlocal last
                    cur = (st.get("idx"), st.get("sub_stage"))
                    if cur != last:
                        transitions.append(cur)
                        last = cur

                await self._drive(sc, 46.0, watch)
                self.assertEqual(sc.bridge.calls, sc.bridge.calls)  # keep linters calm
                # Every one of the 4 events showed its title and days screens...
                for idx in range(4):
                    self.assertIn((idx, "title"), transitions)
                    self.assertIn((idx, "days"), transitions)
                # ...and rotation wrapped back to the first event.
                self.assertIn((0, "title"), transitions[1:])
                self.assertGreaterEqual(sum(1 for c in sc.bridge.timeline if c["name"] == "event.gif"), 4)

    async def test_events_ui_setting_api_validation_preview_and_markup(self):
        base_now = datetime(2025, 12, 31, 12, 0)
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
                        self.assertEqual(r.json()["state"]["duration"], 8)
                        r = await client.put("/api/events", json={"duration": 12, "font": "pixel", "color": "ffb020", "items": [short_ev]})
                        self.assertEqual(r.status_code, 200)
                        self.assertEqual(r.json()["state"]["duration"], 12)
                        r = await client.get("/api/events")
                        self.assertEqual(r.json()["state"]["duration"], 12)
                        self.assertEqual(extras.load_events()["duration"], 12)
                        for raw, expected in ((4, 5), (61, 60), ("bad", 8)):
                            r = await client.put("/api/events", json={"duration": raw, "items": [short_ev]})
                            self.assertEqual(r.status_code, 200)
                            self.assertEqual(r.json()["state"]["duration"], expected)
                        r = await client.put("/api/events", json={"duration": 8, "font": "pixel", "color": "ffb020", "items": [short_ev]})
                        self.assertEqual(r.json()["state"]["duration"], 8)
                        rp = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                        self.assertEqual(rp.status_code, 200)
                        self.assertEqual(rp.headers["content-type"], "image/gif")
                        _frames, delays = _gif_frames(rp.content)
                        # Static title (8 s) + centered days screen (8 s) = 16 s preview cycle.
                        self.assertAlmostEqual(sum(delays) / 1000.0, 16.0, delta=0.25)
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('for="evDuration">Смена экранов, с<', html)
        self.assertIn('id="evDuration" min="5" max="60" value="8"', html)
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("duration: 8", js)
        self.assertIn("Math.max(5, Math.min(60, +EV_UI.duration || 8))", js)
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('"Смена экранов, с": "Screen interval, s"', i18n)
        # After a language switch + reload the Russian UI must not keep html lang="en".
        self.assertIn("document.documentElement.lang = curLang", i18n)


    async def test_events_started_as_playlist_step_rotates_from_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = (extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
                   main.DATA_DIR, main.PANEL_STATE_FILE)
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            extras.PLAYLIST_FILE = Path(tmp) / "playlist.json"
            main.DATA_DIR = Path(tmp)
            main.PANEL_STATE_FILE = Path(tmp) / "panel_state.json"
            clock = _FakeTime()
            br = _FakeBridge(clock, image_delay=0.2, gif_delay=0.2)
            base_now = datetime(2025, 12, 31, 13, 0)
            main._event_media_cache.clear()
            main._event_gif_upload_s = 0.0
            main._event_img_upload_s = 0.0
            main._event_prefetch_task = None
            main._event_prefetch_key = ""
            main._event_cd_lead = 0.18
            extras.save_events({
                "active": False, "font": "pixel", "color": "ffb020", "duration": 5,
                "items": [CUR, NEXT_SHORT],
            })
            extras.save_playlist({"active": True, "current": 0, "step_started_at": 0,
                                  "steps": [{"type": "events"}]})
            fake_clock = mock.Mock()
            fake_clock.time.side_effect = clock.time
            fake_clock.perf_counter.side_effect = clock.perf_counter
            try:
                with mock.patch.object(main, "time", fake_clock), \
                        mock.patch.object(main, "_now_local",
                                         lambda: base_now + timedelta(seconds=clock.t - 1000.0)), \
                        mock.patch.object(main, "_ui_lang", lambda *a: "ru"), \
                        mock.patch.object(main, "_splash_active", lambda: False), \
                        mock.patch.object(main, "bridge", br), \
                        mock.patch.object(main, "_event_last_yearly_sync", 0.0), \
                        mock.patch.object(main, "_alarm_holding", False):
                    await main._playlist_activate({"type": "events"}, force=True)
                    st = extras.load_events()
                    self.assertTrue(st.get("active"))
                    self.assertEqual((st.get("idx"), st.get("sub_stage")), (0, "title"))
                    self.assertEqual([(c[0], c[1]) for c in br.calls], [("/image", "event_title.png")])
                    for _ in range(400):
                        await main._push_events()
                        st = extras.load_events()
                        if st.get("idx") == 1 and st.get("sub_stage") == "title":
                            break
                        clock.t += 0.05
                    self.assertEqual((st.get("idx"), st.get("sub_stage")), (1, "title"))
                    names = [c["name"] for c in br.timeline]
                    self.assertEqual(names.count("event_cd.png"), 5)
                    self.assertEqual(names[-1], "event_title.png")
            finally:
                task = main._event_prefetch_task
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:  # noqa: BLE001
                        pass
                main._event_prefetch_task = None
                main._event_prefetch_key = ""
                main._event_media_cache.clear()
                (extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
                 main.DATA_DIR, main.PANEL_STATE_FILE) = old


class EventInitialCountdownLeadTest(unittest.IsolatedAsyncioTestCase):
    """First live countdown frame after a long scrolling title lands on the title boundary."""

    BASE_NOW = datetime(2025, 12, 31, 12, 0)
    THIRD = {
        "id": "e3", "name": "Старт", "date": "2026-01-08", "time": "00:00",
        "icon": "balloon", "color": "40ff80", "yearly": False,
    }

    async def _drive(self, sc, pred, max_ticks: int = 2400) -> bool:
        for _ in range(max_ticks):
            await main._push_events()
            if pred(extras.load_events()):
                return True
            sc.clock.t += 0.05
        return False

    def _assert_first_tick_on_boundary(self, timeline: list[dict], where: str):
        title_call = next(c for c in timeline
                          if c["path"] == "/gif" and c["name"] == "event_title.gif")
        boundary = title_call["end"] + extras.event_title_duration(NY, CFG)
        first_cd_i = next(i for i, c in enumerate(timeline) if c["name"] == "event_cd.png")
        first_cd = timeline[first_cd_i]
        offset = first_cd["end"] - boundary
        self.assertGreaterEqual(offset, -0.002,
                                f"{where}: countdown started {abs(offset):.3f}s before title end")
        self.assertLessEqual(offset, 0.12,
                             f"{where}: first countdown frame delayed by {offset:.3f}s")
        self.assertGreater(first_cd["start"], title_call["end"], where)
        return title_call, boundary, first_cd, first_cd_i

    async def test_first_countdown_after_long_title_two_events(self):
        for image_delay, gif_delay in (
            (0.1, 0.1), (0.3, 0.3), (0.5, 0.5), (1.0, 1.0),
            # GIF upload latency must not be used as the PNG lead-time.
            (0.1, 1.0), (0.3, 1.0),
        ):
            where = f"image={image_delay} gif={gif_delay}"
            with self.subTest(where):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, [NY, XMAS], self.BASE_NOW,
                                         image_delay=image_delay, gif_delay=gif_delay,
                                         duration=5) as sc:
                        ok = await self._drive(
                            sc, lambda st: st.get("idx") == 1 and st.get("sub_stage") == "days")
                        self.assertTrue(ok, f"{where}: did not reach Christmas days screen")
                        timeline = sc.bridge.timeline
                        # The scrolling title starts with its first-frame PNG calibration.
                        self.assertEqual((timeline[0]["path"], timeline[0]["name"]),
                                         ("/image", "event_first.png"), where)
                        _title, _boundary, first_cd, _i = self._assert_first_tick_on_boundary(
                            timeline, where)

                        cds = [c for c in timeline if c["name"] == "event_cd.png"]
                        self.assertEqual(len(cds), 5, f"{where}: expected 5 countdown ticks")
                        for a, b in zip(cds, cds[1:]):
                            self.assertAlmostEqual(b["end"] - a["end"], 1.0, delta=0.06,
                                                   msg=f"{where}: countdown ticks must be 1.0 s apart")

                        next_title = next(c for c in timeline
                                          if c["path"] == "/gif" and c["name"] == "event_title.gif"
                                          and c is not _title)
                        self.assertAlmostEqual(
                            next_title["end"] - first_cd["end"], 5.0, delta=0.15,
                            msg=f"{where}: countdown screen must last exactly 5 s")
                        self.assertTrue(any(c["path"] == "/gif" and c["name"] == "event.gif"
                                            for c in timeline), f"{where}: Christmas days GIF missing")
                        st = extras.load_events()
                        self.assertEqual((st.get("idx"), st.get("sub_stage")), (1, "days"))

    async def test_first_countdown_after_long_title_three_events(self):
        events = [NY, XMAS, self.THIRD]
        for image_delay, gif_delay in (
            (0.1, 0.1), (0.3, 0.3), (0.5, 0.5), (1.0, 1.0),
        ):
            where = f"3 events image={image_delay} gif={gif_delay}"
            with self.subTest(where):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, events, self.BASE_NOW,
                                         image_delay=image_delay, gif_delay=gif_delay,
                                         duration=5) as sc:
                        transitions = []
                        last = None

                        def pred(st):
                            nonlocal last
                            cur = (st.get("idx"), st.get("sub_stage"))
                            if cur != last:
                                transitions.append(cur)
                                last = cur
                            return cur == (2, "days")

                        ok = await self._drive(sc, pred)
                        self.assertTrue(ok, f"{where}: did not reach the third event days screen")
                        self._assert_first_tick_on_boundary(sc.bridge.timeline, where)
                        # At ~1 s BLE latency the per-second countdown frames can be
                        # uploaded back-to-back inside one tick, so verify countdown by
                        # its media rather than by polling transitions.
                        for expected in ((0, "title"), (1, "title"), (1, "days"),
                                         (2, "title"), (2, "days")):
                            self.assertIn(expected, transitions, f"{where}: missing {expected}")
                        names = [c["name"] for c in sc.bridge.timeline]
                        self.assertEqual(names.count("event_title.gif"), 2, where)  # NY + XMAS
                        self.assertEqual(names.count("event.gif"), 2, where)  # XMAS + THIRD
                        self.assertEqual(names.count("event_cd.png"), 5, where)


if __name__ == "__main__":
    unittest.main()

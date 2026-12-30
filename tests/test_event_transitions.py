"""Regression tests for smooth transitions between event informers."""
from __future__ import annotations

import io
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from PIL import Image

from app import extras, main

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
        self.assertAlmostEqual(media["total_s"], 11.8, delta=0.15)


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

    def __init__(self, clock: _FakeTime):
        self.clock = clock
        self.calls: list[tuple[str, str, bytes]] = []

    async def status(self) -> dict:
        return {"connected": True, "model": {"width": W, "height": H}}

    async def call(self, method: str, path: str, **kw) -> dict:
        upload = kw.get("files", {}).get("file")
        data = upload[1] if upload else b""
        self.calls.append((path, upload[0] if upload else "", data))
        self.clock.t += 0.18 if path == "/image" else 1.0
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
                    # Start on Christmas (idx 1) in its >=24 h days screen.
                    await main._push_events(force=True)
                    self.assertEqual(len(fake_bridge.calls), 1)
                    self.assertEqual(fake_bridge.calls[0][0], "/gif")
                    self.assertEqual(fake_bridge.calls[0][1], "event.gif")

                    # After one full screen the next sorted event is New Year (<24 h):
                    # it must start with the live countdown title GIF, not a days preview GIF.
                    fake_time.t += 12.0
                    await main._push_events()
                    self.assertEqual(len(fake_bridge.calls), 1, "rotation should defer to next tick")
                    await main._push_events()
                    self.assertEqual(len(fake_bridge.calls), 2)
                    self.assertEqual(fake_bridge.calls[1][0], "/gif")
                    self.assertEqual(fake_bridge.calls[1][1], "event_title.gif")
                    frames, _ = _gif_frames(fake_bridge.calls[1][2])
                    colors = [c for c in (_dominant_nonblack(fr) for fr in frames) if c]
                    self.assertTrue(colors)
                    self.assertTrue(all(c[2] > c[0] for c in colors), "New Year title must be blue")
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file


if __name__ == "__main__":
    unittest.main()

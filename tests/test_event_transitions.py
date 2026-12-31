"""Regression tests for Events countdown GIF timing, BLE staging and seamless transitions."""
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


def _base_frames_delays(raw: bytes) -> tuple[list[Image.Image], list[int], list[int]]:
    """Split a panel GIF into logical frames/delays and the tiny anti-wrap hold tail."""
    frames, delays = _gif_frames(raw)
    base_frames, base_delays, tail = [], [], 0
    for i, (fr, d) in enumerate(zip(frames, delays)):
        if i > 0 and i == len(frames) - 1 and d <= extras.EVENT_LIVE_HOLD_MS and fr.tobytes() == frames[i - 1].tobytes():
            tail = d
            continue
        base_frames.append(fr)
        base_delays.append(d)
    return base_frames, base_delays, tail


def _same(a: Image.Image, b: Image.Image) -> bool:
    return a.size == b.size and a.tobytes() == b.tobytes()


def _dominant_nonblack(im: Image.Image) -> tuple[int, int, int] | None:
    colors = im.getcolors(W * H) or []
    colors = [(cnt, col) for cnt, col in colors if col != (0, 0, 0)]
    return max(colors)[1] if colors else None


class EventMediaHoldTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 12, 30, 12, 0)  # New Year: '1 день', Christmas: '7 дней'

    def test_multi_event_days_gif_has_only_tiny_antiwrap_hold(self):
        media = extras.build_event_media(NY, CFG, self.now, True, "ru")
        self.assertEqual(media["phase"], "days")
        self.assertEqual(media["days"], 1)
        self.assertLessEqual(len(media["gif"]), 25500, "panel GIF must fit the slot")
        frames, delays = _gif_frames(media["gif"])
        days_frame = extras._event_days_frame(NY, CFG, 1, False, "ru")
        self.assertTrue(_same(frames[-1], days_frame))
        base_ms = round(media["title_s"] * 1000 / extras.EVENT_FRAME_MS) * extras.EVENT_FRAME_MS
        base_ms += media["count_s"] * 1000
        self.assertAlmostEqual(sum(delays), base_ms + extras.EVENT_ROTATE_HOLD_MS, delta=250)
        self.assertLessEqual(extras.EVENT_ROTATE_HOLD_MS, 300, "old 12 s hold froze the last screen")
        self.assertLessEqual(sum(d for d in delays if d > 200), 300)
        color = _dominant_nonblack(frames[-1])
        self.assertIsNotNone(color)
        self.assertGreater(color[2], color[0], "New Year frame must stay blue")

    def test_next_event_gif_uses_its_own_color_and_short_hold(self):
        media = extras.build_event_media(XMAS, CFG, self.now, True, "ru")
        self.assertEqual(media["days"], 7)
        self.assertLessEqual(len(media["gif"]), 25500)
        frames, delays = _gif_frames(media["gif"])
        self.assertTrue(_same(frames[-1], extras._event_days_frame(XMAS, CFG, 7, False, "ru")))
        self.assertLessEqual(sum(d for d in delays if d > 200), 300)
        color = _dominant_nonblack(frames[-1])
        self.assertIsNotNone(color)
        self.assertGreater(color[0], color[2], "Christmas frame must be red")

    def test_single_event_preview_gif_loops_without_hold(self):
        media = extras.build_event_media(NY, CFG, self.now, False, "ru")
        _, delays = _gif_frames(media["gif"])
        self.assertTrue(all(d <= 200 for d in delays))
        expected = extras.event_title_duration(NY, CFG) + 5.0
        self.assertAlmostEqual(media["total_s"], expected, delta=0.15)


class EventLiveCountdownMediaTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 12, 31, 12, 0)  # New Year < 24 h (live countdown)

    def test_countdown_media_is_one_local_gif_with_exact_1s_delays(self):
        media = extras.build_event_countdown_media(NY, CFG, 8, 5, "ru")
        self.assertLessEqual(len(media["gif"]), 25500)
        frames, delays = _gif_frames(media["gif"])
        expected = [extras.render_event_countdown_frame(NY, CFG, v) for v in (8, 7, 6, 5, 4)]
        self.assertGreaterEqual(len(frames), 5)
        for fr, ex in zip(frames[:5], expected):
            self.assertTrue(_same(fr, ex))
        self.assertEqual(delays[:5], [1000] * 5, "seconds must tick locally every 1000 ms")
        self.assertLessEqual(delays[-1], extras.EVENT_LIVE_HOLD_MS)
        self.assertTrue(_same(frames[-1], expected[-1]))
        # No 00:00:00 frame ever belongs to a live countdown GIF.
        zero = extras.render_event_countdown_frame(NY, CFG, 0)
        self.assertFalse(any(_same(fr, zero) for fr in frames))

    def test_countdown_gif_caps_at_remaining_seconds_without_zero(self):
        media = extras.build_event_countdown_media(NY, CFG, 3, 8, "ru")
        frames, delays = _gif_frames(media["gif"])
        expected = [extras.render_event_countdown_frame(NY, CFG, v) for v in (3, 2, 1)]
        for fr, ex in zip(frames[:3], expected):
            self.assertTrue(_same(fr, ex))
        self.assertEqual(delays[:3], [1000, 1000, 1000])
        self.assertLessEqual(len(frames), 4)  # 3 frames + tiny hold
        self.assertLessEqual(len(media["gif"]), 25500)

    def test_countdown_gif_for_60s_screen_fits_panel_slot(self):
        media = extras.build_event_countdown_media(NY, CFG, 3600, 60, "ru")
        self.assertLessEqual(len(media["gif"]), 25500)
        frames, delays = _gif_frames(media["gif"])
        self.assertGreaterEqual(len(frames), 60)
        self.assertEqual(delays[:60], [1000] * 60)

    def test_title_hold_is_tiny_not_3s_freeze(self):
        media = extras.build_event_title_only_media(NY, CFG, True, "ru")
        frames, delays = _gif_frames(media["gif"])
        self.assertLessEqual(len(media["gif"]), 25500)
        self.assertAlmostEqual(sum(delays[:-1]) / 1000.0, extras.event_title_duration(NY, CFG), delta=0.15)
        self.assertLessEqual(sum(delays[-1:]), extras.EVENT_LIVE_HOLD_MS + 10)
        self.assertLessEqual(extras.EVENT_LIVE_HOLD_MS, 300)
        self.assertTrue(_same(frames[-1], frames[-2]))

    def test_short_title_hold_is_tiny_not_3s_freeze(self):
        ev = dict(NY, name="Отпуск")
        media = extras.build_event_title_only_media(ev, CFG, True, "ru")
        frames, delays = _gif_frames(media["gif"])
        self.assertTrue(_same(frames[-1], extras.render_event_title_frame(ev, CFG)))
        self.assertLessEqual(sum(delays[-1:]), extras.EVENT_LIVE_HOLD_MS + 10)
        self.assertIsNotNone(_dominant_nonblack(frames[-1]))

    def test_countdown_preview_starts_with_title_and_keeps_event_color(self):
        media = extras.build_event_media(NY, CFG, self.now, False, "ru")
        self.assertEqual(media["phase"], "countdown")
        frames, delays = _gif_frames(media["gif"])
        self.assertIsNone(_dominant_nonblack(frames[0]))
        visible = [fr for fr in frames[:20] if _dominant_nonblack(fr) is not None]
        self.assertTrue(visible)
        color = _dominant_nonblack(visible[0])
        self.assertGreater(color[2], color[0])
        val = extras.event_phase(NY, self.now)[1]
        self.assertTrue(_same(frames[-1], extras.render_event_countdown_frame(NY, CFG, val - 4)))
        # Countdown part of preview uses exact 1000 ms delays.
        self.assertEqual(delays[-5:], [1000] * 5)
        self.assertLessEqual(len(media["gif"]), 25500)


class _FakeTime:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def time(self) -> float:
        return self.t

    def perf_counter(self) -> float:
        return self.t


class _FakeBridge:
    """BLE bridge with a serialized panel queue, staged uploads and tiny /show command."""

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
        self.lock = asyncio.Lock()  # panel accepts one BLE operation at a time
        self.slots: dict[str, dict] = {}
        self.uploads: list[dict] = []
        self.displays: list[dict] = []
        self.seq = 0
        # Optional real-hardware failure knobs (off by default, so existing scenarios
        # keep their deterministic behavior):
        self.mode = ""               # "image" | "gif"
        self.active_slot = ""
        self.prime_supported = False  # bridge /stage+prime + /show image->gif sequence
        self.prime_builtin = True    # bridge's /stage reports it handles the prime itself
        self.ignore_gif_same_mode = False  # AC6951C ignores GIF->GIF SHOW_GIF
        self.stage_failures = 0      # remaining /stage failures
        self.show_failures = 0       # remaining /show HTTP errors
        self.show_acked_false = 0    # remaining /show responses with acked=False
        self.show_log: list[dict] = []

    def _next_slot(self, kind: str) -> str:
        self.seq += 1
        return ("img" if kind == "image" else "dyn") + f"{self.seq:06d}"

    async def status(self) -> dict:
        return {"connected": self.connected, "model": {"width": W, "height": H}}

    async def call(self, method: str, path: str, **kw) -> dict:
        async with self.lock:
            t0 = self.clock.t
            if path == "/stage":
                meta = kw.get("data") or {}
                kind = str(meta.get("kind") or "image")
                if self.stage_failures > 0:
                    self.stage_failures -= 1
                    self.clock.t += self.gif_delay
                    self.show_log.append({"op": "stage", "kind": kind, "t": self.clock.t,
                                          "ok": False, "error": "timeout"})
                    raise self.BridgeError(504, "panel upload timeout")
                up = kw.get("files", {}).get("file")
                data = up[1] if up else b""
                self.clock.t += self.image_delay if kind == "image" else self.gif_delay
                name = self._next_slot(kind)
                slot = {"path": "/stage", "kind": kind, "name": name, "start": t0,
                        "end": self.clock.t, "data": data, "file": up[0] if up else ""}
                self.slots[name] = slot
                self.uploads.append(slot)
                prime_name = ""
                prime_on = str(meta.get("prime") or "").strip().lower() in ("1", "true", "yes")
                if kind == "gif" and self.prime_supported and prime_on:
                    try:
                        im = Image.open(io.BytesIO(data))
                        im.seek(0)
                        pbuf = io.BytesIO()
                        im.convert("RGB").save(pbuf, "PNG")
                        png = pbuf.getvalue()
                    except Exception:  # noqa: BLE001
                        png = b""
                    if png:
                        pname = self._next_slot("image")
                        self.clock.t += self.image_delay
                        pslot = {"path": "/stage", "kind": "image", "name": pname,
                                 "start": t0, "end": self.clock.t, "data": png,
                                 "file": "event_prime.png"}
                        self.slots[pname] = pslot
                        slot["prime_name"] = pname
                        slot["prime_data"] = png
                        prime_name = pname
                return {"ok": True, "kind": kind, "name": name,
                        "prime_name": prime_name or None,
                        "prime_builtin": bool(kind == "gif" and self.prime_builtin)}
            if path == "/show":
                payload = kw.get("json") or {}
                kind = str(payload.get("kind") or "image")
                name = str(payload.get("name") or "")
                slot = self.slots.get(name)
                if slot is None:
                    self.show_log.append({"op": "show", "kind": kind, "name": name,
                                          "t": t0, "ok": False, "error": "unknown"})
                    raise self.BridgeError(400, f"unknown staged slot {name}")
                if self.show_failures > 0:
                    self.show_failures -= 1
                    self.clock.t += self.show_delay
                    self.show_log.append({"op": "show", "kind": kind, "name": name,
                                          "t": self.clock.t, "ok": False, "error": "ble"})
                    raise self.BridgeError(502, "BLE write failed")
                if self.show_acked_false > 0:
                    self.show_acked_false -= 1
                    self.clock.t += self.show_delay
                    self.show_log.append({"op": "show", "kind": kind, "name": name,
                                          "t": self.clock.t, "ok": True, "acked": False})
                    return {"ok": True, "kind": kind, "name": name, "acked": False}
                self.clock.t += self.show_delay
                primed = False
                if kind == "gif" and slot.get("prime_name"):
                    # Bridge primes image mode with the first-frame PNG first.
                    self.mode = "image"
                    self.active_slot = str(slot.get("prime_name") or "")
                    primed = True
                if kind == "gif" and self.ignore_gif_same_mode and self.mode == "gif":
                    self.show_log.append({"op": "show", "kind": kind, "name": name,
                                          "t": self.clock.t, "ok": True, "acked": False,
                                          "ignored_same_mode": True})
                    return {"ok": True, "kind": kind, "name": name, "acked": False,
                            "primed": primed}
                self.mode = kind
                self.active_slot = name
                self.show_log.append({"op": "show", "kind": kind, "name": name,
                                      "t": self.clock.t, "ok": True, "acked": True,
                                      "primed": primed})
                self.displays.append({
                    "source": "staged", "kind": slot["kind"], "name": slot["file"],
                    "slot": name, "data": slot["data"],
                    "at": t0 + self.show_delay * 0.5,
                    "show_start": t0, "show_end": self.clock.t,
                    "uploaded_end": slot["end"],
                    "primed": primed,
                })
                return {"ok": True, "kind": kind, "name": name, "acked": True,
                        "primed": primed}
            up = kw.get("files", {}).get("file")
            data = up[1] if up else b""
            name = up[0] if up else ""
            kind = "gif" if path == "/gif" else "image"
            self.clock.t += self.image_delay if kind == "image" else self.gif_delay
            rec = {"path": path, "kind": kind, "name": name, "start": t0,
                   "end": self.clock.t, "data": data, "file": name}
            self.uploads.append(rec)
            if kind == "gif" and self.ignore_gif_same_mode and self.mode == "gif":
                self.show_log.append({"op": "direct", "kind": kind, "name": name,
                                      "t": self.clock.t, "ok": True, "acked": False,
                                      "ignored_same_mode": True})
                return {"ok": True, "acked": False}
            self.mode = kind
            self.active_slot = name
            self.show_log.append({"op": "direct", "kind": kind, "name": name,
                                  "t": self.clock.t, "ok": True, "acked": True})
            self.displays.append({
                "source": "direct", "kind": kind, "name": name, "data": data,
                "at": rec["end"], "show_start": t0, "show_end": rec["end"],
                "uploaded_end": rec["end"],
            })
            return {"ok": True, "acked": True}


class _Scenario:
    """Drives main._push_events with a fake wall clock and a realistic staged bridge."""

    def __init__(self, tmp: str, items: list[dict], base_now: datetime,
                 image_delay: float = 0.2, gif_delay: float = 0.2,
                 duration: int = 5, show_delay: float = 0.05, bridge: _FakeBridge | None = None,
                 countdown_lead_min: int | None = None):
        self.tmp = tmp
        self.items = items
        self.base_now = base_now
        self.duration = duration
        self.countdown_lead_min = countdown_lead_min
        self.clock = _FakeTime()
        self.bridge = bridge or _FakeBridge(self.clock, image_delay=image_delay,
                                            gif_delay=gif_delay, show_delay=show_delay)
        self.patchers = []
        self.history: list[dict] = []

    async def __aenter__(self):
        self.old_data_dir, self.old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
        extras.DATA_DIR = Path(self.tmp)
        extras.EVENTS_FILE = Path(self.tmp) / "events.json"
        main._reset_event_prefetch_cache()
        main._event_gif_upload_s = 0.0
        main._event_img_upload_s = 0.0
        main._event_cd_lead = 0.18
        main._event_show_cmd_s = 0.08
        main._event_stage_unsupported = False
        main._event_prefetch_task = None
        main._event_prefetch_key = ""
        main._event_stage_task = None
        main._event_stage_task_gen = -1
        initial = {
            "active": True, "font": "pixel", "color": "ffb020", "duration": self.duration,
            "idx": 0, "sub_stage": "title", "shown_at": 0.0, "cd_ticks": 0,
            "last_cd_val": -1, "last_key": "", "last_attempt": 0, "stage_dur": None,
            "items": [dict(e) for e in self.items],
        }
        if self.countdown_lead_min is not None:
            initial["countdown_lead_min"] = self.countdown_lead_min
        extras.save_events(initial)
        fake_clock = mock.Mock()
        fake_clock.time.side_effect = self.clock.time
        fake_clock.perf_counter.side_effect = self.clock.perf_counter
        for target in (
            mock.patch.object(main, "time", fake_clock),
            mock.patch.object(main, "_now_local",
                              lambda: self.base_now + timedelta(seconds=self.clock.t - 1000.0)),
            mock.patch.object(main, "_ui_lang", lambda *a: "ru"),
            mock.patch.object(main, "_splash_active", lambda: False),
            mock.patch.object(main, "bridge", self.bridge),
            mock.patch.object(main, "_event_last_yearly_sync", 0.0),
            mock.patch.object(main, "_alarm_holding", False),
        ):
            target.start()
            self.patchers.append(target)
        return self

    async def __aexit__(self, *exc):
        for attr in ("_event_prefetch_task", "_event_stage_task"):
            task = getattr(main, attr)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:  # noqa: BLE001
                    pass
        main._event_prefetch_task = None
        main._event_prefetch_key = ""
        main._event_stage_task = None
        main._event_stage_task_gen = -1
        main._reset_event_prefetch_cache()
        for p in reversed(self.patchers):
            p.stop()
        extras.DATA_DIR, extras.EVENTS_FILE = self.old_data_dir, self.old_events_file

    async def settle(self) -> None:
        """Let prefetch threads and background stage uploads finish (fake clock advances
        by the simulated BLE delay when the staged upload completes)."""
        for _ in range(30):
            pending = [t for t in (main._event_prefetch_task, main._event_stage_task)
                       if t is not None and not t.done()]
            if not pending:
                await asyncio.sleep(0)
                pending = [t for t in (main._event_prefetch_task, main._event_stage_task)
                           if t is not None and not t.done()]
                if not pending:
                    return
            for task in pending:
                try:
                    await asyncio.shield(task)
                except BaseException:  # noqa: BLE001
                    inside = pending.index(task) if task in pending else 0
                    if inside < 0:
                        pass
            await asyncio.sleep(0)

    def _record(self, st: dict) -> None:
        cur = (st.get("idx"), st.get("sub_stage"))
        if not self.history or self.history[-1]["state"] != cur:
            self.history.append({
                "state": cur, "idx": int(st.get("idx") or 0),
                "stage": st.get("sub_stage"), "shown_at": float(st.get("shown_at") or 0.0),
                "stage_dur": st.get("stage_dur"), "clock": self.clock.t,
            })

    async def tick(self, dt: float = 0.05) -> None:
        await main._push_events()
        await self.settle()
        self._record(extras.load_events())
        self.clock.t += dt

    async def tick_until(self, pred, max_ticks: int = 1600) -> bool:
        for _ in range(max_ticks):
            await main._push_events()
            await self.settle()
            st = extras.load_events()
            self._record(st)
            if pred(st):
                return True
            self.clock.t += 0.05
        return False


def _displays_for_event(sc: _Scenario, kind: str | None = None):
    return [d for d in sc.bridge.displays if kind is None or d["kind"] == kind]


def _assert_display_at(sc: _Scenario, state: dict, pred, where: str = "", tol: float = 0.13):
    shown = float(state.get("shown_at") or 0.0)
    for d in sc.bridge.displays:
        if pred(d):
            if abs(d["at"] - shown) <= tol:
                return d
    raise AssertionError(f"{where}: no display landed near state shown_at={shown:.3f} (tol {tol})")


def _find_count_display(sc: _Scenario, ev: dict, cfg: dict, start_val: int):
    expected0 = extras.render_event_countdown_frame(ev, cfg, start_val)
    for d in sc.bridge.displays:
        if d["kind"] == "gif":
            frames, _ = _gif_frames(d["data"])
            if frames and _same(frames[0], expected0):
                return d
    raise AssertionError(f"countdown display for {ev['name']} @ {start_val} not found")


class EventFlowRotationTest(unittest.IsolatedAsyncioTestCase):
    async def test_rotation_to_countdown_event_uses_live_local_count_gif(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_now = datetime(2025, 12, 31, 12, 0)
            async with _Scenario(tmp, [NY, XMAS], base_now, image_delay=0.2, gif_delay=0.5,
                                 duration=5) as sc:
                # First screen is New Year's scrolling title (blue), then its local countdown.
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 0 and st.get("sub_stage") == "count"))
                self.assertEqual((sc.bridge.displays[0]["kind"],
                                  sc.bridge.displays[0]["source"]), ("image", "direct"))
                title_gif = next(d for d in sc.bridge.displays
                                 if d["kind"] == "gif" and d["name"] == "event_title.gif")
                t_frames, _ = _gif_frames(title_gif["data"])
                colors = [c for c in (_dominant_nonblack(fr) for fr in t_frames) if c]
                self.assertTrue(colors)
                self.assertTrue(all(c[2] > c[0] for c in colors), "NY title must be blue")
                # The countdown screen is one staged local GIF, never per-second PNGs.
                st = extras.load_events()
                count_disp = _assert_display_at(
                    sc, st, lambda d: d["kind"] == "gif" and len(d["data"]) > 0, "count start")
                frames, delays = _gif_frames(count_disp["data"])
                self.assertEqual(delays[:5], [1000] * 5)
                self.assertFalse(any(u["kind"] == "image" and u["name"] == "event_cd.png"
                                     for u in sc.bridge.uploads))

    async def test_prefetch_cache_avoids_render_at_switch_and_key_tracks_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_now = datetime(2025, 12, 31, 13, 0)
            async with _Scenario(tmp, [NY, {"id": "e2", "name": "Отпуск", "date": "2026-01-01",
                                            "time": "12:00", "icon": "case", "color": "ff4040",
                                            "yearly": False}],
                                 base_now, duration=5) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("sub_stage") == "count"))
                await sc.settle()
                st = extras.load_events()
                items = extras.sorted_events(st["items"], main._now_local())
                spec = main._event_media_spec(st, items, 0, main._now_local(), "ru")
                key = main._event_spec_cache_key(spec)
                self.assertIn(key, main._event_media_cache or main._event_stage_ready,
                              "next event media must be prefetched/staged")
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
                with mock.patch.object(main, "_build_event_media_sync",
                                       side_effect=AssertionError("rendered at switch")):
                    self.assertTrue(await sc.tick_until(
                        lambda st2: st2.get("idx") == 1 and st2.get("sub_stage") == "title"))
                # The title PNG was staged and shown at the countdown boundary.
                st1 = extras.load_events()
                disp = _assert_display_at(
                    sc, st1, lambda d: d["kind"] == "image" and d["name"] == "event_title.png",
                    "cache hit switch")
                png = Image.open(io.BytesIO(disp["data"])).convert("RGB")
                self.assertTrue(_same(png, extras.render_event_title_frame(
                    {"id": "e2", "name": "Отпуск", "date": "2026-01-01", "time": "12:00",
                     "icon": "case", "color": "ff4040", "yearly": False}, CFG)))

    async def test_countdown_rotation_to_short_title_png_is_seamless_without_gif(self):
        base_now = datetime(2025, 12, 31, 13, 0)
        with tempfile.TemporaryDirectory() as tmp:
            cur = {"id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
                   "icon": "tree", "color": "30d0ff", "yearly": False}
            nxt = {"id": "e2", "name": "Отпуск", "date": "2026-01-01", "time": "12:00",
                   "icon": "case", "color": "ff4040", "yearly": False}
            async with _Scenario(tmp, [cur, nxt], base_now, image_delay=0.2, gif_delay=1.0,
                                 duration=5) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 1 and st.get("sub_stage") == "title"))
                st = extras.load_events()
                # Countdown started when the state switched to (0, count).
                cnt_idx = next(i for i, h in enumerate(sc.history)
                               if h["state"] == (0, "count"))
                cnt_shown = sc.history[cnt_idx]["shown_at"]
                count_disp = next(d for d in sc.bridge.displays if abs(d["at"] - cnt_shown) <= 0.13)
                frames, delays = _gif_frames(count_disp["data"])
                self.assertEqual(delays[:5], [1000] * 5)
                self.assertEqual(len([d for d in delays[:5] if d == 1000]), 5)
                title_disp = next(d for d in sc.bridge.displays
                                  if d["kind"] == "image" and d["name"] == "event_title.png"
                                  and d is not sc.bridge.displays[0])
                # Panel switch happens at the exact countdown boundary (no upload freeze).
                self.assertAlmostEqual(title_disp["at"] - count_disp["at"], 5.0, delta=0.13)
                png = Image.open(io.BytesIO(title_disp["data"])).convert("RGB")
                self.assertTrue(_same(png, extras.render_event_title_frame(nxt, CFG)))
                # No GIF uploaded for the short title itself (start PNG + count GIF only).
                self.assertEqual(len([u for u in sc.bridge.uploads if u["kind"] == "gif"
                                      and u["path"] == "/stage" and u["name"].startswith("dyn")]), 2)
                # Continue into the new event's local countdown.
                self.assertTrue(await sc.tick_until(
                    lambda st2: st2.get("idx") == 1 and st2.get("sub_stage") == "count"))
                st2 = extras.load_events()
                self.assertTrue(str(st2.get("last_key", "")).startswith("cd:1:e2:"))

    async def test_countdown_rotation_to_long_scroll_title_gif_is_seamless(self):
        with tempfile.TemporaryDirectory() as tmp:
            cur = {"id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
                   "icon": "tree", "color": "30d0ff", "yearly": False}
            nxt = {"id": "e2", "name": "Долгий праздник", "date": "2026-01-01", "time": "12:00",
                   "icon": "star", "color": "ff4040", "yearly": False}
            base_now = datetime(2025, 12, 31, 13, 0)
            async with _Scenario(tmp, [cur, nxt], base_now, image_delay=0.2, gif_delay=1.0,
                                 duration=5) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 1 and st.get("sub_stage") == "title"))
                st = extras.load_events()
                cnt_hist = next(h for h in sc.history if h["state"] == (0, "count"))
                count_disp = next(d for d in sc.bridge.displays
                                  if abs(d["at"] - cnt_hist["shown_at"]) <= 0.13)
                title_disp = next(d for d in sc.bridge.displays
                                  if d["kind"] == "gif" and d["name"] == "event_title.gif"
                                  and d is not sc.bridge.displays[0])
                self.assertAlmostEqual(title_disp["at"] - count_disp["at"], 5.0, delta=0.13)
                frames, delays = _gif_frames(title_disp["data"])
                self.assertLessEqual(len(title_disp["data"]), 25500)
                self.assertGreater(len({fr.tobytes() for fr in frames[:-2]}), 1, "title must scroll")
                self.assertLessEqual(sum(delays[-1:]), extras.EVENT_LIVE_HOLD_MS + 10)
                self.assertTrue(_same(frames[-1], frames[-2]))
                # Title must play for the new long title's full scroll duration, then count.
                title_shown = sc.history[next(i for i, h in enumerate(sc.history)
                                              if h["state"] == (1, "title"))]["shown_at"]
                self.assertTrue(await sc.tick_until(
                    lambda st2: st2.get("idx") == 1 and st2.get("sub_stage") == "count"))
                self.assertGreaterEqual(sc.clock.t - title_shown,
                                        extras.event_title_duration(nxt, CFG) - 0.2)

    async def test_countdown_rotation_to_days_gif_with_slow_ble_delays(self):
        base_now = datetime(2025, 12, 31, 13, 0)
        days_expected = extras.event_phase(XMAS, base_now)[1]
        cases = ((0.1, 0.1), (0.3, 0.3), (0.5, 0.5), (0.18, 1.0),
                 (1.0, 1.0), (0.3, 1.0), (0.5, 2.0))
        for image_delay, gif_delay in cases:
            with self.subTest(image_delay=image_delay, gif_delay=gif_delay):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, [NY, XMAS], base_now,
                                         image_delay=image_delay, gif_delay=gif_delay,
                                         duration=5) as sc:
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 1 and st.get("sub_stage") == "days"))
                        st = extras.load_events()
                        # Countdown was one local GIF with 5 one-second frames.
                        cnt_h = next(h for h in sc.history if h["state"] == (0, "count"))
                        count_disp = next(d for d in sc.bridge.displays
                                          if abs(d["at"] - cnt_h["shown_at"]) <= 0.13)
                        c_frames, c_delays = _gif_frames(count_disp["data"])
                        self.assertEqual(c_delays[:5], [1000] * 5)
                        next_title_disp = next(d for d in sc.bridge.displays
                                               if d["kind"] == "gif" and d["name"] == "event_title.gif"
                                               and d["at"] > count_disp["at"] + 0.01)
                        self.assertAlmostEqual(next_title_disp["at"] - count_disp["at"], 5.0, delta=0.14)
                        days_disp = next(d for d in sc.bridge.displays
                                         if d["kind"] == "gif" and d["name"] == "event.gif")
                        xmas_title_dur = extras.event_title_duration(XMAS, CFG)
                        self.assertAlmostEqual(days_disp["at"] - next_title_disp["at"],
                                               xmas_title_dur, delta=0.15)
                        # The days GIF was uploaded (staged) before its show command.
                        self.assertLessEqual(days_disp["uploaded_end"], days_disp["show_start"] + 1e-6)
                        frames, delays = _gif_frames(days_disp["data"])
                        self.assertLessEqual(len(days_disp["data"]), 25500)
                        self.assertTrue(_same(frames[-1], extras._event_days_frame(
                            XMAS, CFG, days_expected, False, "ru")))
                        self.assertLessEqual(sum(d for d in delays if d > 200), 300,
                                             "no multi-second hang tail")
                        color = _dominant_nonblack(frames[-1])
                        self.assertIsNotNone(color)
                        self.assertGreater(color[0], color[2])
                        self.assertEqual(st.get("idx"), 1)
                        self.assertTrue(str(st.get("last_key", "")).startswith("1|True|"))


class EventStrictFsmTest(unittest.IsolatedAsyncioTestCase):
    async def test_countdown_screen_one_local_gif_runs_exact_n_seconds(self):
        base_now = datetime(2025, 12, 31, 13, 0)
        cur = {"id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
               "icon": "tree", "color": "30d0ff", "yearly": False}
        nxt = {"id": "e2", "name": "Отпуск", "date": "2026-01-01", "time": "12:00",
               "icon": "case", "color": "ff4040", "yearly": False}
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [cur, nxt], base_now, image_delay=0.2, gif_delay=0.5,
                                 duration=8) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 1 and st.get("sub_stage") == "title"))
                st_count = next(h for h in sc.history if h["state"] == (0, "count"))
                st_next = next(h for h in sc.history if h["state"] == (1, "title"))
                self.assertAlmostEqual(st_count["stage_dur"], 8.0, places=3)
                count_disp = next(d for d in sc.bridge.displays
                                  if abs(d["at"] - st_count["shown_at"]) <= 0.13)
                frames, delays = _gif_frames(count_disp["data"])
                start_val = extras.event_phase(cur, base_now + timedelta(seconds=st_count["shown_at"] - 1000.0))[1]
                for k in range(8):
                    self.assertTrue(_same(frames[k], extras.render_event_countdown_frame(cur, CFG, start_val - k)))
                self.assertEqual(delays[:8], [1000] * 8)
                next_disp = next(d for d in sc.bridge.displays
                                 if abs(d["at"] - st_next["shown_at"]) <= 0.13)
                self.assertAlmostEqual(next_disp["at"] - count_disp["at"], 8.0, delta=0.13)
                # Exactly one upload of the countdown media, no per-second PNG stream.
                count_uploads = [u for u in sc.bridge.uploads
                                 if u["kind"] == "gif" and u["name"].startswith("dyn")
                                 and _same(_gif_frames(u["data"])[0][0], frames[0])]
                self.assertEqual(len(count_uploads), 1)
                self.assertFalse(any(u["file"].endswith("event_cd.png") for u in sc.bridge.uploads))
                self.assertFalse(any(d["kind"] == "image" and d["name"] == "event_cd.png"
                                     for d in sc.bridge.displays))

    async def test_christmas_title_scroll_not_interrupted(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [XMAS], base_now, duration=5) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("sub_stage") == "days"))
                title_call = next(d for d in sc.bridge.displays
                                  if d["kind"] == "gif" and d["name"] == "event_title.gif")
                days_call = next(d for d in sc.bridge.displays
                                 if d["kind"] == "gif" and d["name"] == "event.gif")
                title_dur = extras.event_title_duration(XMAS, CFG)
                self.assertAlmostEqual(days_call["at"] - title_call["at"], title_dur, delta=0.15)
                self.assertGreaterEqual(days_call["at"] - title_call["at"], title_dur - 0.1)
                frames, delays = _gif_frames(title_call["data"])
                self.assertIsNone(frames[0].getbbox())
                self.assertIsNone(frames[-1].getbbox())
                base_ms = sum(delays[:-1])
                self.assertAlmostEqual(base_ms / 1000.0, title_dur, delta=0.05)
                self.assertLessEqual(sum(delays) / 1000.0, title_dur + extras.EVENT_LIVE_HOLD_MS / 1000.0 + 0.02)

    async def test_days_scroll_screen_finishes_full_exit_before_switch(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        event = {"id": "e21", "name": "Отпуск", "date": "2026-01-21", "time": "12:00",
                 "icon": "case", "color": "ff4040", "yearly": False}
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [event], base_now, duration=5) as sc:
                days_disp = None
                next_title = None
                for _ in range(600):
                    await main._push_events()
                    await sc.settle()
                    self._record_scene(sc)
                    st = extras.load_events()
                    if days_disp is None:
                        days_disp = next((d for d in sc.bridge.displays
                                          if d["kind"] == "gif" and d["name"] == "event.gif"), None)
                    if days_disp is not None:
                        idx_d = sc.bridge.displays.index(days_disp)
                        next_title = next((d for d in sc.bridge.displays[idx_d + 1:]
                                           if d["kind"] == "image" and d["name"] == "event_title.png"), None)
                        if next_title is not None:
                            break
                    sc.clock.t += 0.05
                self.assertIsNotNone(days_disp)
                self.assertIsNotNone(next_title)
                cfg = {"font": "pixel", "color": "ffb020", "duration": 5}
                screen_s = extras.event_days_screen_duration(event, cfg, 21, False, "ru")
                scroll_s = extras.event_days_scroll_duration(event, cfg, 21, False, "ru")
                self.assertGreaterEqual(screen_s, scroll_s)
                self.assertAlmostEqual(next_title["at"] - days_disp["at"], screen_s, delta=0.15)
                self.assertGreaterEqual(next_title["at"] - days_disp["at"], scroll_s - 0.1)

    @staticmethod
    def _record_scene(sc: _Scenario) -> None:
        sc._record(extras.load_events())

    async def test_more_than_two_events_rotate_all_screens(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        events = [
            {"id": "e0", "name": "НГ", "date": "2026-01-05", "time": "00:00",
             "icon": "tree", "color": "30d0ff", "yearly": False},
            {"id": "e1", "name": "Отпуск", "date": "2026-01-06", "time": "00:00",
             "icon": "case", "color": "ff4040", "yearly": False},
            {"id": "e2", "name": "Старт", "date": "2026-01-07", "time": "00:00",
             "icon": "balloon", "color": "40ff80", "yearly": False},
            {"id": "e3", "name": "Финиш", "date": "2026-01-08", "time": "00:00",
             "icon": "star", "color": "ffb020", "yearly": False},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, events, base_now, duration=5) as sc:
                end = sc.clock.t + 46.0
                while sc.clock.t < end:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.05
                states = {h["state"] for h in sc.history}
                for idx in range(4):
                    self.assertIn((idx, "title"), states)
                    self.assertIn((idx, "days"), states)
                self.assertGreaterEqual(sum(1 for u in sc.bridge.uploads
                                            if u["path"] == "/stage" and u["name"].startswith("dyn")), 4)
                self.assertFalse(any(u["file"].endswith("event_cd.png") for u in sc.bridge.uploads))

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
            main._reset_event_prefetch_cache()
            main._event_gif_upload_s = 0.0
            main._event_img_upload_s = 0.0
            main._event_cd_lead = 0.18
            main._event_show_cmd_s = 0.08
            main._event_stage_unsupported = False
            main._event_prefetch_task = None
            main._event_prefetch_key = ""
            main._event_stage_task = None
            main._event_stage_task_gen = -1
            cur = {"id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
                   "icon": "tree", "color": "30d0ff", "yearly": False}
            nxt = {"id": "e2", "name": "Отпуск", "date": "2026-01-01", "time": "12:00",
                   "icon": "case", "color": "ff4040", "yearly": False}
            extras.save_events({
                "active": False, "font": "pixel", "color": "ffb020", "duration": 5,
                "items": [cur, nxt],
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

                    async def settle():
                        for _ in range(20):
                            pending = [t for t in (main._event_prefetch_task, main._event_stage_task)
                                       if t is not None and not t.done()]
                            if not pending:
                                await asyncio.sleep(0)
                                pending = [t for t in (main._event_prefetch_task, main._event_stage_task)
                                           if t is not None and not t.done()]
                                if not pending:
                                    return
                            for t in pending:
                                try:
                                    await asyncio.shield(t)
                                except BaseException:  # noqa: BLE001
                                    pass
                            await asyncio.sleep(0)

                    await settle()
                    st = extras.load_events()
                    self.assertTrue(st.get("active"))
                    self.assertEqual((st.get("idx"), st.get("sub_stage")), (0, "title"))
                    self.assertEqual(br.displays[0]["kind"], "image")
                    self.assertEqual(br.displays[0]["name"], "event_title.png")
                    for _ in range(600):
                        await main._push_events()
                        await settle()
                        st = extras.load_events()
                        if st.get("idx") == 1 and st.get("sub_stage") == "title":
                            break
                        clock.t += 0.05
                    self.assertEqual((st.get("idx"), st.get("sub_stage")), (1, "title"))
                    self.assertFalse(any(u["file"].endswith("event_cd.png") for u in br.uploads))
                    # One local GIF for the countdown screen, then the staged PNG title.
                    self.assertTrue(any(d["kind"] == "gif" for d in br.displays))
                    self.assertEqual(br.displays[-1]["kind"], "image")
                    self.assertEqual(br.displays[-1]["name"], "event_title.png")
            finally:
                for attr in ("_event_prefetch_task", "_event_stage_task"):
                    t = getattr(main, attr)
                    if t is not None and not t.done():
                        t.cancel()
                        try:
                            await t
                        except BaseException:  # noqa: BLE001
                            pass
                main._reset_event_prefetch_cache()
                main._event_prefetch_task = None
                main._event_prefetch_key = ""
                main._event_stage_task = None
                main._event_stage_task_gen = -1
                (extras.DATA_DIR, extras.EVENTS_FILE, extras.PLAYLIST_FILE,
                 main.DATA_DIR, main.PANEL_STATE_FILE) = old


class EventInitialCountdownStagingTest(unittest.IsolatedAsyncioTestCase):
    BASE_NOW = datetime(2025, 12, 31, 12, 0)
    THIRD = {
        "id": "e3", "name": "Старт", "date": "2026-01-08", "time": "00:00",
        "icon": "balloon", "color": "40ff80", "yearly": False,
    }

    async def _drive_until(self, sc: _Scenario, pred, max_ticks: int = 3000) -> bool:
        for _ in range(max_ticks):
            await main._push_events()
            await sc.settle()
            st = extras.load_events()
            sc._record(st)
            if pred(st):
                return True
            sc.clock.t += 0.05
        return False

    def _count_and_title(self, sc: _Scenario, where: str):
        title_call = next(d for d in sc.bridge.displays
                          if d["kind"] == "gif" and d["name"] == "event_title.gif")
        cnt_h = next((h for h in sc.history if h["state"] == (0, "count")), None)
        self.assertIsNotNone(cnt_h, f"{where}: countdown state never started")
        boundary = title_call["at"] + extras.event_title_duration(NY, CFG)
        count_disp = next(d for d in sc.bridge.displays
                          if abs(d["at"] - boundary) <= 0.15 and d["kind"] == "gif")
        # Countdown frame 0 must be valid and start exactly at the title boundary.
        offset = count_disp["at"] - boundary
        self.assertGreaterEqual(offset, -0.15, f"{where}: countdown started {abs(offset):.3f}s early")
        self.assertLessEqual(offset, 0.15, f"{where}: first countdown screen delayed by {offset:.3f}s")
        # Its media is one staged local GIF, never per-second PNGs.
        self.assertEqual(count_disp["source"], "staged")
        self.assertLessEqual(count_disp["uploaded_end"], count_disp["show_start"] + 1e-6,
                             f"{where}: countdown upload was not finished before show")
        frames, delays = _gif_frames(count_disp["data"])
        self.assertEqual(delays[:5], [1000] * 5, f"{where}: local countdown must tick at 1 s")
        self.assertFalse(any(u["file"].endswith("event_cd.png") for u in sc.bridge.uploads))
        return title_call, count_disp

    async def test_first_countdown_after_long_title_two_events(self):
        for image_delay, gif_delay in (
            (0.1, 0.1), (0.3, 0.3), (0.5, 0.5), (1.0, 1.0),
            (0.1, 1.0), (0.3, 1.0), (0.5, 2.0),
        ):
            where = f"image={image_delay} gif={gif_delay}"
            with self.subTest(where):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, [NY, XMAS], self.BASE_NOW,
                                         image_delay=image_delay, gif_delay=gif_delay,
                                         duration=5) as sc:
                        ok = await self._drive_until(
                            sc, lambda st: st.get("idx") == 1 and st.get("sub_stage") == "days")
                        self.assertTrue(ok, f"{where}: did not reach Christmas days screen")
                        timeline = sc.bridge.displays
                        self.assertEqual((timeline[0]["kind"], timeline[0]["name"]),
                                         ("image", "event_first.png"), where)
                        _title, count_disp = self._count_and_title(sc, where)
                        # Next event title is staged and shown exactly 5 s later, then days.
                        next_title = next(d for d in sc.bridge.displays
                                          if d["kind"] == "gif" and d["name"] == "event_title.gif"
                                          and d is not _title)
                        self.assertAlmostEqual(next_title["at"] - count_disp["at"], 5.0, delta=0.15,
                                               msg=f"{where}: countdown screen must last exactly 5 s")
                        days_disp = next(d for d in sc.bridge.displays
                                         if d["kind"] == "gif" and d["name"] == "event.gif")
                        self.assertLessEqual(days_disp["uploaded_end"], days_disp["show_start"] + 1e-6)
                        st = extras.load_events()
                        self.assertEqual((st.get("idx"), st.get("sub_stage")), (1, "days"))

    async def test_first_countdown_after_long_title_three_events(self):
        events = [NY, XMAS, self.THIRD]
        for image_delay, gif_delay in (
            (0.1, 0.1), (0.3, 0.3), (0.5, 0.5), (1.0, 1.0), (0.2, 2.0),
        ):
            where = f"3 events image={image_delay} gif={gif_delay}"
            with self.subTest(where):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(tmp, events, self.BASE_NOW,
                                         image_delay=image_delay, gif_delay=gif_delay,
                                         duration=5) as sc:
                        ok = await self._drive_until(
                            sc, lambda st: st.get("idx") == 2 and st.get("sub_stage") == "days")
                        self.assertTrue(ok, f"{where}: did not reach the third event days screen")
                        self._count_and_title(sc, where)
                        states = {h["state"] for h in sc.history}
                        for expected in ((0, "title"), (0, "count"), (1, "title"),
                                         (1, "days"), (2, "title"), (2, "days")):
                            self.assertIn(expected, states, f"{where}: missing {expected}")
                        upload_names = [u["file"] for u in sc.bridge.uploads]
                        self.assertGreaterEqual(sum(1 for n in upload_names if n == "event_title.gif"), 1, where)
                        self.assertFalse(any(n.endswith("event_cd.png") for n in upload_names))
                        # Each countdown screen had exactly one staged local GIF.
                        titles = [d for d in sc.bridge.displays
                                  if d["kind"] == "gif" and d["name"] == "event_title.gif"]
                        self.assertGreaterEqual(len(titles), 2, where)  # NY + XMAS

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
                        frames0, delays0 = _gif_frames(r0.content)
                        self.assertLessEqual(len(r0.content), 25500)
                        val0 = extras.event_phase(dict(NY, id="e1"), base_now)[1]
                        self.assertEqual(delays0[-5:], [1000] * 5)
                        self.assertEqual(frames0[-1].tobytes(), extras.render_event_countdown_frame(
                            dict(NY, id="e1"), dict(CFG), val0 - 4).tobytes())

                        r1 = await client.get("/api/events/preview", params={"index": 1, "lang": "ru"})
                        self.assertEqual(r1.status_code, 200)
                        frames1, delays1 = _gif_frames(r1.content)
                        self.assertTrue(_same(frames1[-1], extras._event_days_frame(
                            XMAS, CFG, 6, False, "ru")))
                        self.assertTrue(all(d <= 200 for d in delays1))
                        color = _dominant_nonblack(frames1[-1])
                        self.assertIsNotNone(color)
                        self.assertGreater(color[0], color[2])
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file


class MidnightSaluteTest(unittest.IsolatedAsyncioTestCase):
    """The live countdown must switch to fireworks exactly at 00:00:00, never freeze on 00:00:00."""

    def setUp(self):
        self.ny = {"id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
                   "icon": "tree", "color": "30d0ff", "yearly": False}
        self.next_ev = {"id": "e2", "name": "Отпуск", "date": "2026-01-01", "time": "12:00",
                        "icon": "case", "color": "ff4040", "yearly": False}

    async def _run_midnight(self, base_now: datetime, duration: int, gif_delay: float):
        with tempfile.TemporaryDirectory() as tmp:
            # Legacy rotation behavior (countdown_lead_min=0); continuous countdown has its
            # own regression tests in test_event_continuous.py.
            async with _Scenario(tmp, [self.ny, self.next_ev], base_now,
                                 image_delay=0.2, gif_delay=gif_delay, duration=duration,
                                 countdown_lead_min=0) as sc:
                target_at = sc.clock.t + (datetime(2026, 1, 1, 0, 0) - base_now).total_seconds()
                end = target_at + 1.0
                while sc.clock.t < end:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.05
                # Find the celebration display and the countdown display before it.
                celebrate = next(d for d in sc.bridge.displays
                                 if d["kind"] == "gif" and d["name"] == "event_cel.gif")
                # Fireworks appear right at midnight (pre-staged, no upload pause).
                self.assertAlmostEqual(celebrate["at"], target_at, delta=0.16,
                                       msg="celebration must not hang past 00:00:00")
                self.assertLessEqual(celebrate["uploaded_end"], celebrate["show_start"] + 1e-6,
                                     "celebration GIF must be preloaded before midnight")
                cel_frames, _ = _gif_frames(celebrate["data"])
                self.assertGreaterEqual(len(cel_frames), 8)
                self.assertTrue(any(_dominant_nonblack(fr) for fr in cel_frames))
                # No displayed countdown GIF contains a 00:00:00 frame.
                zero = extras.render_event_countdown_frame(self.ny, CFG, 0)
                for d in sc.bridge.displays:
                    if d["kind"] != "gif":
                        continue
                    frames, delays = _gif_frames(d["data"])
                    if any(_same(fr, zero) for fr in frames):
                        self.fail("countdown GIF must never contain a 00:00:00 frame")
                # A countdown before midnight ticks locally at 1 s and lands at 00:00.
                count_displays = [d for d in sc.bridge.displays
                                  if d["kind"] == "gif" and d["name"] != "event_cel.gif"
                                  and d["name"] != "event_title.gif" and d["data"]]
                self.assertTrue(count_displays)
                last_count = count_displays[-1]
                c_frames, c_delays = _gif_frames(last_count["data"])
                self.assertEqual(c_delays[:-1], [1000] * (len(c_delays) - 1))
                # The last countdown screen switches to celebrate at most ~200 ms late.
                self.assertLessEqual(celebrate["at"] - last_count["at"], duration + 0.2)
                return sc.bridge

    async def test_midnight_short_countdown_to_fireworks_with_slow_upload(self):
        # Title 8 s from 23:59:50 -> countdown capped at 1.8 s -> fireworks at 00:00:00.
        br = await self._run_midnight(datetime(2025, 12, 31, 23, 59, 50), 8, 2.0)
        count_shows = [d for d in br.displays if d["kind"] == "gif"
                       and d["name"] != "event_cel.gif" and d["name"] != "event_title.gif"]
        self.assertTrue(count_shows)
        frames, delays = _gif_frames(count_shows[-1]["data"])
        # Countdown 00:00:02, 00:00:01 only (never 00:00:00), one second each.
        self.assertEqual(delays[:-1], [1000, 1000])

    async def test_midnight_two_events_no_hang(self):
        await self._run_midnight(datetime(2025, 12, 31, 23, 59, 52), 5, 1.0)

    async def test_midnight_three_events_no_hang_and_fireworks_on_time(self):
        third = {"id": "e3", "name": "Старт", "date": "2026-01-08", "time": "00:00",
                 "icon": "balloon", "color": "40ff80", "yearly": False}
        base_now = datetime(2025, 12, 31, 23, 59, 53)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [self.ny, self.next_ev, third], base_now,
                                 image_delay=0.2, gif_delay=1.0, duration=5,
                                 countdown_lead_min=0) as sc:
                target_at = sc.clock.t + (datetime(2026, 1, 1, 0, 0) - base_now).total_seconds()
                end = target_at + 1.0
                while sc.clock.t < end:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.05
                celebrate = next(d for d in sc.bridge.displays
                                 if d["kind"] == "gif" and d["name"] == "event_cel.gif")
                self.assertAlmostEqual(celebrate["at"], target_at, delta=0.16)
                self.assertLessEqual(celebrate["uploaded_end"], celebrate["show_start"] + 1e-6)
                self.assertFalse(any(u["file"].endswith("event_cd.png") for u in sc.bridge.uploads))
                self.assertIn((0, "celebrate"), {h["state"] for h in sc.history})


if __name__ == "__main__":
    unittest.main()


class BridgeStageProtocolTest(unittest.IsolatedAsyncioTestCase):
    """The bridge /stage + /show protocol uploads without changing the screen."""

    async def asyncSetUp(self):
        from bridge import bridge as b
        self.b = b
        self.old_pj, self.old_found, self.old_lock = b.panel.pj, b.panel.found, b.panel.lock
        self.pj = _FakePanel()
        b.panel.pj = self.pj
        b.panel.found = type("F", (), {"model": type("M", (), {"width": W, "height": H})(),
                                      "name": "P0AE", "address": "a4:00:00:00:00:01"})()
        b.panel.lock = asyncio.Lock()
        # Keep slot namespace deterministic for this test.
        if hasattr(b, "_reset_slot_state"):
            b._reset_slot_state()
        else:
            b._img_slot_seq = 0
            b._gif_slot_seq = 0

    async def asyncTearDown(self):
        self.b.panel.pj, self.b.panel.found, self.b.panel.lock = self.old_pj, self.old_found, self.old_lock

    async def test_stage_uploads_without_show_then_show_sends_tiny_command(self):
        from starlette.datastructures import Headers, UploadFile
        gif = extras.build_event_countdown_media(NY, CFG, 8, 5, "ru")["gif"]
        up = UploadFile(file=io.BytesIO(gif), filename="event_count.gif", headers=Headers({}))
        res = await self.b.stage(file=up, kind="gif", fit="stretch", speed=600, raw=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "gif")
        self.assertEqual(res["bytes"], len(gif))
        self.assertEqual(len(self.pj.uploads), 1)
        self.assertEqual(self.pj.uploads[0], (res["name"], gif))
        self.assertEqual(self.pj.cmds, [], "staging must not display/change the screen")
        shown = await self.b.show_staged(self.b.ShowReq(kind="gif", name=res["name"], speed=600))
        self.assertTrue(shown["ok"])
        self.assertEqual(len(self.pj.cmds), 1)
        cmd, payload = self.pj.cmds[0]
        self.assertEqual(cmd, 0x0C)  # SHOW_GIF
        self.assertIn(res["name"].encode(), payload)
        self.assertLess(len(payload), 40, "switch command is tiny, not a file upload")

    async def test_png_stage_and_show_img_roundtrip(self):
        from starlette.datastructures import Headers, UploadFile
        png = extras._encode_png(extras.render_event_title_frame(NY, CFG))
        up = UploadFile(file=io.BytesIO(png), filename="event_title.png", headers=Headers({}))
        res = await self.b.stage(file=up, kind="image", fit="stretch", speed=600, raw=False)
        self.assertEqual(res["kind"], "image")
        self.assertEqual(self.pj.uploads[0][1], png)
        await self.b.show_staged(self.b.ShowReq(kind="image", name=res["name"]))
        self.assertEqual(self.pj.cmds[0][0], 0x0B)  # SHOW_IMG

    async def test_slot_names_rotate_through_four_before_reuse(self):
        names = [self.b._next_gif_slot() for _ in range(5)]
        self.assertEqual(names[:4], ["dyn000001", "dyn000002", "dyn000003", "dyn000004"])
        self.assertEqual(names[4], "dyn000001")
        with self.assertRaises(Exception):
            await self.b.show_staged(self.b.ShowReq(kind="gif", name="bad-name"))


class _FakePanel:
    def __init__(self):
        self.model = type("M", (), {"width": W, "height": H})()
        self.uploads: list[tuple[str, bytes]] = []
        self.cmds: list[tuple[int, bytes]] = []

    async def upload(self, name: str, data: bytes) -> None:
        self.uploads.append((name, data))

    async def _send_cmd(self, cmd: int, payload: bytes) -> None:
        self.cmds.append((cmd, payload))


class QueuedSlowBridgeTest(unittest.IsolatedAsyncioTestCase):
    """A serialized queue with 2 s uploads must never make /show wait behind an upload."""

    async def test_show_never_queues_behind_slow_upload_and_boundaries_stay_exact(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        events = [NY, XMAS, {"id": "e3", "name": "Старт", "date": "2026-01-08", "time": "00:00",
                             "icon": "balloon", "color": "40ff80", "yearly": False}]
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, events, base_now, image_delay=2.0, gif_delay=2.0,
                                 duration=5, show_delay=0.05) as sc:
                end = sc.clock.t + 28.0
                while sc.clock.t < end:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.05
                staged = [d for d in sc.bridge.displays if d["source"] == "staged"]
                self.assertGreaterEqual(len(staged), 4)
                for d in staged:
                    self.assertLessEqual(d["uploaded_end"], d["show_start"] + 1e-6)
                # No /show overlapped an upload on the serialized bridge queue.
                intervals = [(u["start"], u["end"]) for u in sc.bridge.uploads]
                for d in staged:
                    for a, b in intervals:
                        if a == d["uploaded_end"] and abs((a - d["uploaded_end"])) < 1e-6:
                            continue
                        self.assertFalse(d["show_start"] < a < d["show_end"] and b > d["show_end"],
                                         "show command waited inside an upload")
                # Every consecutive staged switch respects its previous logical duration.
                for prev, nxt in zip(sc.bridge.displays, sc.bridge.displays[1:]):
                    if nxt["source"] != "staged":
                        continue
                    # Find the state that started at prev's display time.
                    match = next((h for h in sc.history
                                  if abs(h["shown_at"] - prev["at"]) <= 0.15 and h["stage_dur"]), None)
                    if match is not None:
                        self.assertAlmostEqual(nxt["at"] - prev["at"], float(match["stage_dur"]),
                                               delta=0.15,
                                               msg=f"boundary {match['state']} drifted")

    async def test_short_countdown_lookahead_keeps_celebration_preloaded(self):
        short = {"id": "e1", "name": "НГ", "date": "2026-01-01", "time": "00:00",
                 "icon": "tree", "color": "30d0ff", "yearly": False}
        base_now = datetime(2025, 12, 31, 23, 59, 49)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [short, XMAS], base_now, image_delay=2.0, gif_delay=2.0,
                                 duration=8, show_delay=0.15, countdown_lead_min=0) as sc:
                target_at = sc.clock.t + (datetime(2026, 1, 1, 0, 0) - base_now).total_seconds()
                end = target_at + 0.8
                while sc.clock.t < end:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.05
                cel = next(d for d in sc.bridge.displays if d["name"] == "event_cel.gif")
                # Celebrate was staged during the title before the short countdown even began.
                cnt_h = next(h for h in sc.history if h["state"] == (0, "count"))
                self.assertLess(cel["uploaded_end"], cnt_h["shown_at"])
                self.assertAlmostEqual(cel["at"], target_at, delta=0.16)
                self.assertLessEqual(cel["uploaded_end"], cel["show_start"] + 1e-6)

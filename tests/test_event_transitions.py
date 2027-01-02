"""Regression tests for hardware-timed Events GIFs, SHOW_IMG->SHOW_GIF priming, live preview caching and AC6951C BLE safety."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import struct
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


def _gif_gce_delays_cs(raw: bytes) -> list[int]:
    """Extract raw uint16 GCE delay_cs values directly from GIF89a binary stream."""
    assert raw[:6] in (b"GIF89a", b"GIF87a"), "invalid GIF header"
    _w, _h, packed = struct.unpack("<HHB", raw[6:11])
    pos = 13 + (3 * (1 << ((packed & 7) + 1)) if (packed & 0x80) else 0)
    delays_cs: list[int] = []
    while pos < len(raw):
        sep = raw[pos]
        if sep == 0x3B:
            break
        if sep == 0x21:
            fn = raw[pos + 1]
            if fn == 0xF9 and raw[pos + 2] == 4:
                d_cs = struct.unpack("<H", raw[pos + 4 : pos + 6])[0]
                delays_cs.append(d_cs)
                pos += 8
            else:
                pos += 2
                while pos < len(raw) and raw[pos] != 0:
                    pos += 1 + raw[pos]
                pos += 1
        elif sep == 0x2C:
            ipack = raw[pos + 9]
            pos += 10 + (3 * (1 << ((ipack & 7) + 1)) if (ipack & 0x80) else 0)
            pos += 1  # LZW minimum code size
            while pos < len(raw) and raw[pos] != 0:
                pos += 1 + raw[pos]
            pos += 1
        else:
            raise AssertionError(f"unexpected GIF block 0x{sep:02X} at {pos}")
    return delays_cs


def _assert_ac6951c_gce_delays_safe(raw: bytes) -> list[int]:
    """Verify every GCE delay_cs fits AC6951C signed int16_t millisecond math (delay_cs * 10 <= 32767)."""
    delays_cs = _gif_gce_delays_cs(raw)
    assert delays_cs, "GIF has zero GCE blocks"
    for idx, d_cs in enumerate(delays_cs):
        if d_cs < 2 or d_cs * 10 > 32767:
            raise AssertionError(
                f"AC6951C int16_t GCE overflow at frame {idx}: delay_cs={d_cs} ({d_cs * 10} ms > 32767 ms)"
            )
    return delays_cs


def _dominant_nonblack(im: Image.Image) -> tuple[int, int, int] | None:
    colors = im.getcolors(W * H) or []
    colors = [(cnt, col) for cnt, col in colors if col != (0, 0, 0)]
    return max(colors)[1] if colors else None


class EventMediaCompactAndHoldTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 12, 30, 12, 0)  # New Year: '1 день', Christmas: '7 дней'

    def test_static_days_gif_rle_merges_to_two_tiny_frames_and_splits_above_30s_for_int16_safety(self):
        cfg8 = dict(CFG, duration=8)
        for days, ev in ((6, XMAS), (7, XMAS), (1, NY)):
            media = extras.build_event_days_screen_media(ev, cfg8, days, False, "ru", hold_tail=True)
            _assert_ac6951c_gce_delays_safe(media["gif"])
            frames, delays = _gif_frames(media["gif"])
            self.assertEqual(len(frames), 2)
            self.assertLess(len(media["gif"]), 700)
            self.assertAlmostEqual(sum(delays) / 1000.0, 8.0 + extras.EVENT_ROTATE_HOLD_MS / 1000.0, delta=0.05)
            self.assertTrue(_same(frames[0], extras._event_days_frame(ev, cfg8, days, False, "ru")))

        # Bug A1 regression: duration=45..60 s must never emit delay_cs * 10 > 32767 ms (int16_t overflow on AC6951C).
        for dur in (33, 45, 60):
            cfg_long = dict(CFG, duration=dur)
            media_d = extras.build_event_days_screen_media(XMAS, cfg_long, 7, False, "ru", hold_tail=True)
            d_cs = _assert_ac6951c_gce_delays_safe(media_d["gif"])
            self.assertTrue(all(c <= 3000 for c in d_cs))
            _f, delays_d = _gif_frames(media_d["gif"])
            self.assertAlmostEqual(
                sum(delays_d) / 1000.0, float(dur) + extras.EVENT_ROTATE_HOLD_MS / 1000.0, delta=0.05,
            )
            media_t = extras.build_event_title_only_media(CUR, cfg_long, True, "ru")
            t_cs = _assert_ac6951c_gce_delays_safe(media_t["gif"])
            self.assertTrue(all(c <= 3000 for c in t_cs))
            _ft, delays_t = _gif_frames(media_t["gif"])
            self.assertAlmostEqual(
                sum(delays_t) / 1000.0, float(dur) + extras.EVENT_LIVE_HOLD_MS / 1000.0, delta=0.05,
            )

    def test_countdown_gif_12s_fits_single_rpc_slot_at_exact_1000ms_delays(self):
        self.assertEqual(extras.EVENT_CONT_SEGMENT_S, 12)
        self.assertEqual(extras.EVENT_CONT_MAX_TAIL_S, 13)
        media = extras.build_event_countdown_media(
            NY, CFG, 720, extras.EVENT_CONT_SEGMENT_S, "ru",
            first_delay_ms=650, include_sprite=False,
        )
        _assert_ac6951c_gce_delays_safe(media["gif"])
        self.assertLessEqual(len(media["gif"]), 3500, "12s segment must fit ESP32 single-RPC upload_small (<=3500 B)")
        self.assertEqual(media["sprite"], b"")
        base_f, base_d, tail = _base_frames_delays(media["gif"])
        self.assertEqual(len(base_f), 12)
        self.assertEqual(base_d[0], 650)
        self.assertEqual(base_d[1:], [1000] * 11)
        self.assertEqual(tail, extras.EVENT_LIVE_HOLD_MS)
        # Verify balanced tail planner eliminates 1..6 s runt segments for all continuous runs >= 14 s.
        for sv in range(14, 750):
            rem = sv
            segs = []
            while rem > 0:
                n = extras.plan_event_cont_ticks(rem)
                segs.append(n)
                rem -= n
            self.assertGreaterEqual(segs[-1], 7, f"runt final segment {segs} for start_val={sv}")
            self.assertLessEqual(segs[-1], 13, f"oversized final segment {segs} for start_val={sv}")

    def test_celebrate_gif_is_compact_infinite_loop_with_bright_frame0_burst(self):
        for ev in (NY, XMAS, VACATION):
            media = extras.build_event_celebrate_media(ev, CFG, "ru")
            raw = media["gif"]
            _assert_ac6951c_gce_delays_safe(raw)
            self.assertIn(b"NETSCAPE2.0\x03\x01\x00\x00\x00", raw)
            self.assertLessEqual(len(raw), 12000)
            frames, delays = _gif_frames(raw)
            self.assertGreater(len({fr.tobytes() for fr in frames}), 10)
            self.assertTrue(all(d == media["interval_ms"] for d in delays))
            # Bug B4 regression: frame 0 (primed via SHOW_IMG right at 00:00:00) must already be a bright full-screen burst.
            px0 = frames[0].load()
            bright_px = 0
            lit_xs = []
            for y in range(H):
                for x in range(W):
                    r, g, b = px0[x, y]
                    if r + g + b > 30:
                        lit_xs.append(x)
                    if max(r, g, b) >= 170:
                        bright_px += 1
            self.assertGreaterEqual(bright_px, 35, "frame 0 must open on a bright fireworks burst at 00:00:00")
            self.assertGreaterEqual(max(lit_xs) - min(lit_xs), 45, "frame 0 fireworks must span across the 64 px panel")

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
    """AC6951C + ESP32 v2.8.2 + bridge.py hardware model:
    - Honest byte-proportional BLE transfer latency by default: `delay = 0.12 + len(bytes) / 9000.0`
      (explicit fixed `image_delay`/`gif_delay` overrides remain supported for sweep subtests).
    - AC6951C mode_switch case 2 (SHOW_GIF, 0x1E1CF52) adds `+0.10 s` startup before frame 0,
      and signed int16_t GCE delay arithmetic (0x1E293E4) requires `delay_cs * 10 <= 32767`.
    - Any BLE upload (/image, /gif, /stage) immediately stops an active animated GIF decoder;
      if sent before `SHOW_GIF + 0.10 s + logical_s` finishes, records frozen_early.
    - POST /gif mirrors bridge.py's _show_gif_reliable: primes via SHOW_IMG whenever `prime=true`,
      `prime_b64` is provided, leaving GIF mode, or uploading a GIF > 3500 B."""

    class BridgeError(Exception):
        def __init__(self, status: int = 502, detail: str = "bridge error"):
            super().__init__(detail)
            self.status = status
            self.detail = detail

    def __init__(self, clock: _FakeTime, image_delay: float | None = None, gif_delay: float | None = None,
                 show_delay: float = 0.05, connected: bool = True,
                 byte_rate_bps: float = 9000.0, rpc_overhead_s: float = 0.12,
                 show_gif_startup_s: float = 0.10):
        self.clock = clock
        self.image_delay = image_delay
        self.gif_delay = gif_delay
        self.show_delay = show_delay
        self.connected = connected
        self.byte_rate_bps = byte_rate_bps
        self.rpc_overhead_s = rpc_overhead_s
        self.show_gif_startup_s = show_gif_startup_s
        self.lock = asyncio.Lock()
        self.calls: list[tuple[str, str, bytes]] = []
        self.timeline: list[dict] = []
        self.uploads: list[dict] = []
        self.displays: list[dict] = []
        self.stage_calls: list[dict] = []
        self.frozen_early: list[dict] = []
        self.active_anim: dict | None = None
        self.panel_mode: str = ""  # "image" | "gif"
        self.allow_user_override: bool = False

    def _ble_s(self, n_bytes: int, fixed: float | None = None) -> float:
        if fixed is not None:
            return fixed
        return self.rpc_overhead_s + max(1, int(n_bytes)) / self.byte_rate_bps

    async def status(self) -> dict:
        return {"connected": self.connected, "model": {"width": W, "height": H}}

    async def panel_size(self) -> tuple[int, int]:
        return (W, H)

    def _check_ac6951c_upload_freeze(self, t0: float, path: str, filename: str) -> None:
        anim = self.active_anim
        if anim is None or self.allow_user_override:
            self.active_anim = None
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
        self.active_anim = None

    async def call(self, method: str, path: str, **kw) -> dict:
        async with self.lock:
            t0 = self.clock.t
            up = (kw.get("files") or {}).get("file")
            filename = up[0] if up else ""
            data = up[1] if up else b""
            form = kw.get("data") or {}
            if path in ("/stage", "/show"):
                self.stage_calls.append({"path": path, "at": t0, "file": filename})
            if path == "/stage":
                self._check_ac6951c_upload_freeze(t0, path, filename)
                kind = str(form.get("kind") or "image")
                if kind == "gif" and data:
                    _assert_ac6951c_gce_delays_safe(data)
                self.clock.t += self._ble_s(
                    len(data), self.image_delay if kind == "image" else self.gif_delay,
                )
                entry = {"path": path, "name": filename, "start": t0, "end": self.clock.t, "data": data}
                self.uploads.append(entry)
                self.timeline.append(entry)
                return {"ok": True, "kind": kind, "name": "dyn000001"}
            if path == "/image":
                self._check_ac6951c_upload_freeze(t0, path, filename)
                self.clock.t += self._ble_s(len(data), self.image_delay)
                t1 = self.clock.t
                self.panel_mode = "image"
                self.calls.append((path, filename, data))
                entry = {
                    "path": path, "kind": "image", "name": filename,
                    "start": t0, "first_visible_at": t1, "end": t1, "at": t1, "data": data,
                    "primed": False, "animated": False, "expected_s": 0.0,
                }
                self.uploads.append(entry)
                self.timeline.append(entry)
                self.displays.append(entry)
                return {"ok": True, "fit": "stretch"}
            if path == "/gif":
                self._check_ac6951c_upload_freeze(t0, path, filename)
                _assert_ac6951c_gce_delays_safe(data)
                raw_b64 = str(form.get("prime_b64") or "").strip()
                prime_override = base64.b64decode(raw_b64) if raw_b64 else b""
                force_prime = (
                    str(form.get("prime") or "").lower() in ("1", "true", "yes")
                    or bool(prime_override)
                )
                primed = force_prime or (self.panel_mode == "gif") or (len(data) > 3500)
                first_vis = t0
                if primed:
                    prime_len = len(prime_override) if prime_override else 420
                    self.clock.t += self._ble_s(prime_len, self.image_delay)
                    first_vis = self.clock.t
                    self.panel_mode = "image"
                if self.gif_delay is not None:
                    base_img = self.image_delay if self.image_delay is not None else 0.15
                    self.clock.t += self.gif_delay if len(data) > 3500 else min(self.gif_delay, base_img + 0.05)
                else:
                    self.clock.t += self._ble_s(len(data), None)
                t1 = self.clock.t
                if not primed:
                    first_vis = t1 + self.show_gif_startup_s
                self.panel_mode = "gif"
                self.calls.append((path, filename, data))
                frames, delays = _gif_frames(data)
                animated = len({fr.tobytes() for fr in frames}) > 1
                if filename == "event_cel.gif":
                    expected_s = self.show_gif_startup_s + sum(delays) / 1000.0
                else:
                    _bf, base_delays, _tail = _base_frames_delays(data)
                    expected_s = self.show_gif_startup_s + sum(base_delays) / 1000.0
                if animated:
                    self.active_anim = {
                        "name": filename,
                        "started_at": t1,
                        "frame0_at": t1 + self.show_gif_startup_s,
                        "expected_s": expected_s,
                        "expected_end": t1 + expected_s,
                    }
                entry = {
                    "path": path, "kind": "gif", "name": filename,
                    "start": t0, "first_visible_at": first_vis, "end": t1, "at": t1,
                    "frame0_at": t1 + self.show_gif_startup_s,
                    "data": data, "prime_png": prime_override,
                    "primed": primed, "animated": animated, "expected_s": expected_s,
                }
                self.uploads.append(entry)
                self.timeline.append(entry)
                self.displays.append(entry)
                return {"ok": True, "speed": 600, "primed": primed}
            return {"ok": True}


class _Scenario:
    """Drives main._push_events with a fake wall clock and AC6951C-modeled fake BLE bridge."""

    def __init__(self, tmp: str, items: list[dict], base_now: datetime,
                 image_delay: float | None = None, gif_delay: float | None = None,
                 show_delay: float = 0.05,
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
        main._event_ble_scale = 0.0
        main._event_cd_lead = 0.15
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

    async def tick_until(self, pred, max_ticks: int = 2500) -> bool:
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


class EventSeamlessDirectRotationTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_events_new_year_and_christmas_full_scroll_and_crystal_countdown_across_ble_delays(self):
        base_now = datetime(2025, 12, 31, 12, 0)  # NY < 24h (countdown), XMAS = 6 days
        xmas_scroll_s = extras.event_title_duration(XMAS, dict(CFG, duration=8))
        for image_delay, gif_delay in ((0.1, 0.1), (0.15, 0.35), (0.25, 0.85)):
            with self.subTest(image_delay=image_delay, gif_delay=gif_delay):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(
                        tmp, [NY, XMAS], base_now,
                        image_delay=image_delay, gif_delay=gif_delay, duration=8,
                    ) as sc:
                        # 1) NY scrolling title -> NY 8s hardware count_gif (1 upload, 0 BLE during 8s!)
                        #    -> XMAS single combined >=24h event.gif (Title -> Icon & 6 days in 1 GIF!)
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 1 and st.get("sub_stage") == "days"
                        ))
                        cnt_calls = [c for c in sc.bridge.displays if c["name"] == "event_count.gif"]
                        self.assertEqual(len(cnt_calls), 1, "8s countdown must be 1 local hardware GIF, not 8 PNGs")
                        base_f, base_d, _tail = _base_frames_delays(cnt_calls[0]["data"])
                        self.assertEqual(len(base_f), 8)
                        self.assertEqual(base_d[1:], [1000] * 7)
                        # First visible prime frame of XMAS illuminates right after count_gif ends (no 2s freeze).
                        xmas_call = sc.bridge.displays[-1]
                        self.assertEqual(xmas_call["name"], "event.gif")
                        self.assertLessEqual(
                            xmas_call["first_visible_at"] - (cnt_calls[0]["end"] + cnt_calls[0]["expected_s"]),
                            image_delay + 0.08,
                        )
                        xmas_shown = float(extras.load_events().get("shown_at") or 0.0)

                        # 2) Rotate back to NY title only AFTER full XMAS (title scroll + 8s days) finishes.
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 0 and st.get("sub_stage") == "title",
                            max_ticks=1500,
                        ))
                        ny_back_call = sc.bridge.displays[-1]
                        self.assertGreaterEqual(ny_back_call["start"] - xmas_shown, xmas_scroll_s + 8.0 - 1e-3)
                        self.assertEqual(sc.bridge.stage_calls, [])
                        self.assertEqual(sc.bridge.frozen_early, [])

    async def test_three_events_rotation_ru_and_en_no_freezes(self):
        base_now = datetime(2025, 12, 31, 12, 0)
        for lang in ("ru", "en"):
            with self.subTest(lang=lang):
                with tempfile.TemporaryDirectory() as tmp:
                    async with _Scenario(
                        tmp, [NY, XMAS, VACATION], base_now,
                        image_delay=0.15, gif_delay=0.4, duration=5, lang=lang,
                    ) as sc:
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 2 and st.get("sub_stage") == "days",
                            max_ticks=2500,
                        ))
                        self.assertTrue(await sc.tick_until(
                            lambda st: st.get("idx") == 0 and st.get("sub_stage") == "title"
                            and len(sc.history) >= 6,
                            max_ticks=2500,
                        ))
                        days_gifs = [d for d in sc.bridge.displays if d["name"] == "event.gif"]
                        xmas_frames, _ = _gif_frames(days_gifs[0]["data"])
                        self.assertTrue(_same(
                            xmas_frames[-1],
                            extras._event_days_frame(XMAS, dict(CFG, duration=5), 6, False, lang),
                        ))
                        self.assertEqual(sc.bridge.stage_calls, [])
                        self.assertEqual(sc.bridge.frozen_early, [])

    async def test_prefetch_cache_avoids_render_at_switch_with_zero_ble_traffic(self):
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [CUR, NEXT_SHORT], datetime(2025, 12, 31, 13, 0)) as sc:
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("idx") == 0 and st.get("sub_stage") == "count"
                ))
                # Advance 2 s inside count_gif so background RAM prefetch of NEXT_SHORT title finishes.
                for _ in range(40):
                    await main._push_events()
                    await sc.settle()
                    sc.clock.t += 0.05
                self.assertTrue(main._event_media_cache, "next screen must be pre-rendered in RAM")
                self.assertEqual(sc.bridge.stage_calls, [])
                with mock.patch.object(main, "_build_event_media_sync",
                                       side_effect=AssertionError("rendered on BLE switch path")):
                    self.assertTrue(await sc.tick_until(
                        lambda st2: st2.get("idx") == 1 and st2.get("sub_stage") == "title"
                    ))

    async def test_live_preview_polling_caches_sprites_and_never_rebuilds_heavy_gifs(self):
        """Frequent browser polling of /api/panel/live and /api/panel/live/sprite must never
        re-encode 140-frame GIFs on every poll or call build_event_media."""
        base_now = datetime(2025, 12, 31, 23, 59, 45)  # val <= 60 (used to trigger 2x/s full GIF rebuild!)
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [NY, XMAS], base_now, duration=8, countdown_lead_min=0) as sc:
                await main._push_events()
                await sc.settle()
                self.assertEqual(extras.load_events()["sub_stage"], "title")
                title_builds = 0
                orig_title = extras.build_event_title_only_media

                def counted_title(*a, **kw):
                    nonlocal title_builds
                    title_builds += 1
                    return orig_title(*a, **kw)

                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    with mock.patch.object(extras, "build_event_title_only_media", side_effect=counted_title), \
                            mock.patch.object(extras, "build_event_media",
                                              side_effect=AssertionError("heavy build_event_media called in live poll")):
                        have = ""
                        for _ in range(15):
                            rm = await client.get("/api/panel/live", params={"have": have})
                            self.assertEqual(rm.status_code, 200)
                            meta = rm.json()
                            self.assertTrue(meta["key"].startswith("events:cdtitle:"),
                                            "sub_stage=title must keep stable cdtitle key even when val <= 60")
                            if meta["key"] != have:
                                rs = await client.get("/api/panel/live/sprite")
                                self.assertEqual(rs.status_code, 200)
                                have = meta["key"]
                            sc.clock.t += 0.2
                        self.assertEqual(title_builds, 1, "15 browser polls must build title sprite only ONCE")

                        # Advance into countdown screen and poll 12 times across 2 seconds:
                        self.assertTrue(await sc.tick_until(lambda st: st.get("sub_stage") == "count"))
                        cd_renders = 0
                        orig_cd = extras.render_event_countdown_frame

                        def counted_cd(*a, **kw):
                            nonlocal cd_renders
                            cd_renders += 1
                            return orig_cd(*a, **kw)

                        with mock.patch.object(extras, "render_event_countdown_frame", side_effect=counted_cd):
                            for i in range(12):
                                rm = await client.get("/api/panel/live", params={"have": ""})
                                self.assertEqual(rm.status_code, 200)
                                self.assertIn("sprite_b64", rm.json())
                                if i == 5:
                                    sc.clock.t += 1.0  # advance by 1 second once
                        self.assertLessEqual(cd_renders, 2, "memoized 1-frame countdown preview renders once per second")

    async def test_celebrate_climax_has_zero_ble_uploads_then_rotates_after_180s_when_multi(self):
        base_now = datetime(2025, 12, 31, 23, 59, 56)  # 4 s before New Year
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(
                tmp, [CUR, XMAS], base_now,
                image_delay=0.15, gif_delay=0.30, duration=8, countdown_lead_min=10,
            ) as sc:
                target_at = sc.clock.t + 4.0
                while sc.clock.t < target_at + 175.0:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.1
                cel_calls = [d for d in sc.bridge.displays if d["name"] == "event_cel.gif"]
                self.assertEqual(len(cel_calls), 1)
                cel_end = cel_calls[0]["end"]
                self.assertAlmostEqual(cel_calls[0]["first_visible_at"], target_at, delta=0.45)
                after_cel = [u for u in sc.bridge.uploads if u["start"] > cel_end + 1e-6]
                self.assertEqual(after_cel, [], "ZERO BLE uploads allowed during 3-minute fireworks climax!")

                while sc.clock.t < target_at + 186.0:
                    await main._push_events()
                    await sc.settle()
                    sc._record(extras.load_events())
                    sc.clock.t += 0.1
                self.assertIn((1, "days"), [h["state"] for h in sc.history])
                self.assertEqual(sc.bridge.stage_calls, [])
                self.assertEqual(sc.bridge.frozen_early, [])


class BridgeDirectSlotAndPrimeTest(unittest.IsolatedAsyncioTestCase):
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

    async def test_gif_to_gif_automatically_primes_show_img_and_rotates_eight_slots_with_sha_cache(self):
        from starlette.datastructures import Headers, UploadFile
        gifs = [extras.build_event_days_screen_media(XMAS, CFG, d, False, "ru")["gif"] for d in range(1, 10)]
        gif_names = []
        for i, g_bytes in enumerate(gifs):
            up = UploadFile(file=io.BytesIO(g_bytes), filename="event.gif", headers=Headers({}))
            res = await self.b.gif(file=up, speed=600, raw=True)
            gif_names.append(res["name"])
            if i >= 1:
                self.assertTrue(res["primed"], "consecutive GIF->GIF must prime via SHOW_IMG on AC6951C")
        self.assertEqual(
            gif_names,
            [
                "dyn000001", "dyn000002", "dyn000003", "dyn000004",
                "dyn000005", "dyn000006", "dyn000007", "dyn000008",
                "dyn000001",
            ],
        )
        # Repeating the currently active GIF is a zero-command no-op.
        seq_before = len(self.pj.sequence)
        same_up = UploadFile(file=io.BytesIO(gifs[-1]), filename="event.gif", headers=Headers({}))
        same_res = await self.b.gif(file=same_up, speed=600, raw=True)
        self.assertTrue(same_res["cached"])
        self.assertTrue(same_res["noop"])
        self.assertEqual(len(self.pj.sequence), seq_before)

        # Custom prime_b64 override primes exact supplied PNG bytes even from non-GIF mode.
        self.b._reset_slot_state()
        self.pj.sequence.clear()
        self.pj.last_png = b""
        custom_png = extras._encode_png(extras.render_event_countdown_frame(NY, CFG, 85))
        up2 = UploadFile(file=io.BytesIO(gifs[0]), filename="event_cont.gif", headers=Headers({}))
        res2 = await self.b.gif(
            file=up2, speed=600, raw=True, prime=True,
            prime_b64=base64.b64encode(custom_png).decode("ascii"),
        )
        self.assertTrue(res2["primed"])
        self.assertEqual([op for op, _ in self.pj.sequence], ["img", "gif"])
        self.assertEqual(self.pj.last_png, custom_png)


class _DirectPanel:
    def __init__(self):
        self.model = type("M", (), {"width": W, "height": H})()
        self.sequence: list[tuple[str, str]] = []
        self.last_png: bytes = b""

    async def show_png(self, png: bytes, name: str | None = None) -> None:
        self.last_png = png
        self.sequence.append(("img", name or ""))

    async def show_gif(self, gif: bytes, speed: int = 600, name: str | None = None) -> None:
        self.sequence.append(("gif", name or ""))


if __name__ == "__main__":
    unittest.main()

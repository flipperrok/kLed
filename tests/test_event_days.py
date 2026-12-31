"""Regression tests for event day pluralization, event display order and fixed 16 px scrolling."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from PIL import Image

from app import extras, fonts as kfonts

ROOT = Path(__file__).resolve().parent.parent


class PluralDaysTest(unittest.TestCase):
    def test_ru_plural(self):
        cases = {
            0: "0 дней",
            1: "1 день",
            2: "2 дня",
            3: "3 дня",
            4: "4 дня",
            5: "5 дней",
            10: "10 дней",
            11: "11 дней",
            12: "12 дней",
            13: "13 дней",
            14: "14 дней",
            15: "15 дней",
            20: "20 дней",
            21: "21 день",
            22: "22 дня",
            25: "25 дней",
            31: "31 день",
            101: "101 день",
            102: "102 дня",
            111: "111 дней",
            112: "112 дней",
            121: "121 день",
            122: "122 дня",
        }
        for n, expected in cases.items():
            with self.subTest(n=n):
                self.assertEqual(extras.plural_days(n, "ru"), expected)

    def test_en_plural(self):
        cases = {
            0: "0 days",
            1: "1 day",
            2: "2 days",
            5: "5 days",
            11: "11 days",
            21: "21 days",
            22: "22 days",
            25: "25 days",
        }
        for n, expected in cases.items():
            with self.subTest(n=n):
                self.assertEqual(extras.plural_days(n, "en"), expected)

    def test_default_lang_is_english(self):
        self.assertEqual(extras.plural_days(1), "1 day")
        self.assertEqual(extras.plural_days(2), "2 days")


class EventMediaOrderTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 1, 12, 0)
        self.event = {
            "id": "e1",
            "name": "Trip",
            "date": "2026-01-03",
            "time": "12:00",
            "icon": "case",
            "color": "",
            "yearly": False,
        }
        self.cfg = {"font": "pixel", "color": "ffb020", "duration": 5}

    def _gif_frames(self, raw: bytes) -> list[Image.Image]:
        im = Image.open(io.BytesIO(raw))
        frames = []
        for i in range(getattr(im, "n_frames", 1)):
            im.seek(i)
            frames.append(im.convert("RGB").copy())
        return frames

    def _same(self, a: Image.Image, b: Image.Image) -> bool:
        return a.size == b.size and a.tobytes() == b.tobytes()

    def test_title_first_then_icon_and_days(self):
        media = extras.build_event_media(self.event, self.cfg, self.now, False, "en")
        self.assertEqual(media["phase"], "days")
        self.assertEqual(media["days"], 2)
        self.assertEqual(media["label"], "event “Trip” · 2 days")
        frames = self._gif_frames(media["gif"])
        title_frame = extras.render_event_title_frame(self.event, self.cfg)
        days_frame = extras._event_days_frame(self.event, self.cfg, 2, False, "en")
        self.assertTrue(self._same(frames[0], title_frame))
        self.assertTrue(self._same(frames[-1], days_frame))
        first_days = next(i for i, fr in enumerate(frames) if self._same(fr, days_frame))
        self.assertGreater(first_days, 0)

    def test_russian_label_uses_full_declension(self):
        media = extras.build_event_media(self.event, self.cfg, self.now, False, "ru")
        self.assertEqual(media["label"], "событие «Trip» · 2 дня")

    def test_countdown_title_first_then_icon_and_time(self):
        event = dict(self.event, date="2026-01-01", time="17:00")
        media = extras.build_event_media(event, self.cfg, self.now, False, "en")
        self.assertEqual(media["phase"], "countdown")
        frames = self._gif_frames(media["gif"])
        title_frame = extras.render_event_title_frame(event, self.cfg)
        self.assertTrue(self._same(frames[0], title_frame))
        val = extras.event_phase(event, self.now)[1]
        cd_frame = extras.render_event_countdown_frame(event, self.cfg, val)
        self.assertTrue(any(self._same(fr, cd_frame) for fr in frames[1:]))

    def test_all_plural_frames_render(self):
        for lang in ("ru", "en"):
            for days in (0, 1, 2, 5, 11, 21, 22, 25):
                with self.subTest(lang=lang, days=days):
                    img = extras._event_days_frame(self.event, self.cfg, days, False, lang)
                    self.assertEqual(img.size, (extras.W, extras.H))
                    self.assertTrue(img.getbbox() is not None)


class EventFontConsistencyTest(unittest.TestCase):
    """Every Events text surface uses the single fixed 16 px TerminusPixel16-Bold face."""

    def setUp(self):
        self.event = {
            "id": "e-font",
            "name": "Новый год",
            "date": "2027-01-01",
            "time": "00:00",
            "icon": "gift",
            "color": "",
            "yearly": True,
        }
        self.cfg = {"font": "pixel", "color": "ffb020", "duration": 5}

    def _expected_days_frame(self, cfg, event, mask, x):
        img = Image.new("RGB", (extras.W, extras.H), extras.BLACK)
        accent = extras._rgb(event.get("color") or cfg.get("color"), extras.AMBER)
        ic = extras._icon_14(event.get("icon") or "gift", accent)
        img.paste(ic, (1, 1), ic)
        kfonts.paste_strip(img, mask, x, accent, clip_x0=extras.EVENT_TERM_X0, clip_x1=extras.W)
        return img

    def test_new_year_1_day_and_christmas_7_days_share_title_font_strike(self):
        cases = [
            ("Новый год", "1 день", 1),
            ("Рождество", "7 дней", 7),
        ]
        for name, term, days in cases:
            with self.subTest(name=name, term=term):
                event = dict(self.event, name=name)
                title_mask = extras.event_title_mask(self.cfg, name)
                term_mask = extras.event_text_mask(self.cfg, term)
                expected_title = kfonts.render_strip_mask(name, size=kfonts.FIXED_FONT_SIZE, font_key="pixel", panel_h=16)
                expected_term = kfonts.render_strip_mask(term, size=kfonts.FIXED_FONT_SIZE, font_key="pixel", panel_h=16)
                self.assertEqual(title_mask.tobytes(), expected_title.tobytes())
                self.assertEqual(term_mask.tobytes(), expected_term.tobytes())
                # A smaller size request normalises to the same fixed 16 px strike (no shrink).
                same_size = kfonts.render_strip_mask(term, size=12, font_key="pixel", panel_h=16)
                self.assertEqual(term_mask.tobytes(), same_size.tobytes())
                self.assertLessEqual(term_mask.width, extras.EVENT_TERM_W)
                x = extras.EVENT_TERM_X0 + (extras.EVENT_TERM_W - term_mask.width) // 2
                frame = extras._event_days_frame(event, self.cfg, days, False, "ru")
                expected_frame = self._expected_days_frame(self.cfg, event, term_mask, x)
                self.assertEqual(frame.tobytes(), expected_frame.tobytes())
                frames = extras._event_days_frames(event, self.cfg, days, False, "ru", count_frames=15)
                self.assertEqual(len({fr.tobytes() for fr in frames}), 1, "short term must stay centered, no scroll")

    def test_legacy_font_configs_normalize_to_single_pixel_face(self):
        terms = ["1 день", "2 дня", "7 дней", "21 день", "25 дней", "101 день",
                 "1 day", "7 days", "ПРОШЛО", "PASSED"]
        for legacy in ("pixel", "pixel_thin", "arcade", "bold", "regular", "micro_font", "unknown"):
            cfg = dict(self.cfg, font=legacy)
            key, size = extras.event_text_style(cfg)
            self.assertEqual(key, "pixel")
            self.assertEqual(size, 16)
            for term in terms:
                with self.subTest(font=legacy, term=term):
                    mask = extras.event_text_mask(cfg, term)
                    expected = kfonts.render_strip_mask(term, size=16, font_key="pixel", panel_h=16)
                    self.assertEqual(mask.tobytes(), expected.tobytes())

    def _text_region_blank(self, frame: Image.Image) -> bool:
        for y in range(extras.H):
            for x in range(extras.EVENT_TERM_X0, extras.W):
                if frame.getpixel((x, y)) != (0, 0, 0):
                    return False
        return True

    def test_long_day_term_scrolls_in_same_font_instead_of_shrinking(self):
        frames = extras._event_days_frames(self.event, self.cfg, 21, False, "ru", count_frames=15)
        self.assertEqual(len(frames), 15)
        self.assertGreater(len({fr.tobytes() for fr in frames}), 1)
        term_mask = extras.event_text_mask(self.cfg, "21 день")
        self.assertGreater(term_mask.width, extras.EVENT_TERM_W)
        for fr in frames:
            self.assertEqual(fr.size, (extras.W, extras.H))
            self.assertTrue(fr.getbbox() is not None)
        # The marquee enters completely from the right and exits completely on the left.
        self.assertTrue(self._text_region_blank(frames[0]))
        self.assertTrue(self._text_region_blank(frames[-1]))
        self.assertTrue(any(not self._text_region_blank(fr) for fr in frames[1:-1]))
        # The whole tail of the term is revealed at some point during the pass.
        all_frames, _delays, _dur = extras._event_days_timed_frames(self.event, self.cfg, 21, False, "ru")
        tail_x = extras.EVENT_TERM_X0 - (term_mask.width - extras.EVENT_TERM_W)
        tail_frame = extras._event_days_compose(self.event, self.cfg, term_mask, tail_x)
        self.assertIn(tail_frame.tobytes(), {fr.tobytes() for fr in all_frames})

    def test_365_and_1298_days_use_fixed_16px_face_and_scroll(self):
        for days, term in ((365, "365 дней"), (1298, "1298 дней")):
            with self.subTest(days=days):
                mask = extras.event_text_mask(self.cfg, term)
                expected = kfonts.render_strip_mask(term, size=16, font_key="pixel", panel_h=16)
                self.assertEqual(mask.width, expected.width)
                self.assertEqual(mask.tobytes(), expected.tobytes())
                self.assertGreater(mask.width, extras.EVENT_TERM_W)
                frames = extras._event_days_frames(self.event, self.cfg, days, False, "ru", count_frames=60)
                self.assertGreater(len({fr.tobytes() for fr in frames}), 2)
                # First and last frames are completely off the 48 px text window.
                self.assertTrue(self._text_region_blank(frames[0]))
                self.assertTrue(self._text_region_blank(frames[-1]))
                all_frames, _delays, _dur = extras._event_days_timed_frames(self.event, self.cfg, days, False, "ru")
                tail_x = extras.EVENT_TERM_X0 - (mask.width - extras.EVENT_TERM_W)
                tail_frame = extras._event_days_compose(self.event, self.cfg, mask, tail_x)
                self.assertIn(tail_frame.tobytes(), {fr.tobytes() for fr in all_frames})
                # The screen waits for the full exit before switching to the next screen.
                screen_s = extras.event_days_screen_duration(self.event, self.cfg, days, False, "ru")
                scroll_s = extras.event_days_scroll_duration(self.event, self.cfg, days, False, "ru")
                self.assertAlmostEqual(scroll_s, (extras.EVENT_TERM_W + mask.width + 4) / 20.0, places=6)
                self.assertGreaterEqual(screen_s, scroll_s)
                self.assertGreaterEqual(screen_s, 5.0)

    def test_live_countdown_uses_compact_14px_canonical_font_with_tracking(self):
        event = dict(self.event, name="Рождество")
        for legacy in ("pixel", "pixel_thin", "arcade", "bold", "regular"):
            cfg = dict(self.cfg, font=legacy)
            frame = extras.render_event_countdown_frame(event, cfg, 3600)
            accent = extras._rgb(cfg["color"], extras.AMBER)
            key, _size = extras.event_text_style(cfg)
            self.assertEqual(key, "pixel")
            mask = kfonts.render_compact_strip_mask(
                "01:00:00", size=extras.EVENT_COUNTDOWN_SIZE,
                font_key=key, panel_h=16, gap=extras.EVENT_COUNTDOWN_GAP,
            )
            self.assertLessEqual(mask.width, extras.EVENT_TERM_W)
            # Same canonical face at 14 px: the global 16 px strike stays unchanged for
            # every other surface, and the countdown does not fall back to gap=0.
            self.assertEqual(extras.EVENT_COUNTDOWN_SIZE, 14)
            self.assertEqual(extras.EVENT_COUNTDOWN_GAP, 1)
            self.assertNotEqual(
                mask.tobytes(),
                kfonts.render_strip_mask("01:00:00", size=16, font_key="pixel", panel_h=16, gap=0).tobytes(),
            )
            x = extras.EVENT_TERM_X0 + max(0, (extras.EVENT_TERM_W - mask.width) // 2)
            expected = self._expected_days_frame(cfg, event, mask, x)
            px = expected.load()
            for yy in range(extras.H):
                for mx in range(mask.width):
                    xx = x + mx
                    if extras.EVENT_TERM_X0 <= xx < extras.W and mask.getpixel((mx, yy)):
                        px[xx, yy] = accent
            self.assertEqual(frame.tobytes(), expected.tobytes())


class EventCountdownSpacingTest(unittest.TestCase):
    """Live HH:MM:SS digits and colons must be separated by blank pixel columns."""

    def setUp(self):
        self.event = {
            "id": "e-space",
            "name": "Рождество",
            "date": "2027-01-01",
            "time": "00:00",
            "icon": "gift",
            "color": "ffb020",
            "yearly": False,
        }
        self.cfg = {"font": "pixel", "color": "ffb020", "duration": 5}

    def test_countdown_digits_and_colons_have_clear_gaps(self):
        samples = [
            0, 1, 2, 3, 9, 10, 59, 60, 3599, 3600, 3601,
            7 * 3600 + 8 * 60 + 9,        # 07:08:09 (digits 0,7,8,9)
            12 * 3600 + 34 * 60 + 56,     # 12:34:56 (digits 1..6)
            17 * 3600 + 23 * 60 + 48,     # 17:23:48 (owner repro)
            19 * 3600 + 9 * 60 + 59,      # 19:09:59
            22 * 3600 + 22 * 60 + 22,
            23 * 3600 + 59 * 60 + 59,     # widest case
        ]
        for rem in samples:
            with self.subTest(rem=rem):
                img = extras.render_event_countdown_frame(self.event, self.cfg, rem)
                # Columns with any lit text pixel in the countdown box (icon ends at x=14).
                ink = [
                    any(img.getpixel((x, y)) != (0, 0, 0) for y in range(extras.H))
                    for x in range(extras.EVENT_TERM_X0, extras.W)
                ]
                runs: list[tuple[int, int]] = []
                start = None
                for i, lit in enumerate(ink + [False]):
                    if lit and start is None:
                        start = i
                    elif not lit and start is not None:
                        runs.append((start, i))
                        start = None
                # Eight glyphs (6 digits + 2 colons), each its own run of lit columns.
                self.assertEqual(len(runs), 8, f"expected 8 separate glyphs, got {runs}")
                for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
                    self.assertGreaterEqual(
                        next_start - prev_end, 1,
                        "adjacent countdown glyphs must have at least one blank column",
                    )


class EventScreenTimingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {"font": "pixel", "color": "ffb020"}
        self.event = {
            "id": "e-timing",
            "name": "Отпуск",
            "date": "2027-01-01",
            "time": "00:00",
            "icon": "case",
            "color": "",
            "yearly": False,
        }

    def test_screen_interval_defaults_and_validation(self):
        self.assertEqual(extras.EVENT_DEFAULT_SCREEN_S, 8)
        self.assertEqual(extras.EVENTS_DEFAULT["duration"], 8)
        cases = {None: 8, "": 8, "bad": 8, 3: 5, 4: 5, 5: 5, 8: 8, 60: 60, 99: 60, "12": 12, 7.6: 8}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(extras.normalize_event_screen_s(raw), expected)

    def test_old_events_json_migrates_duration_and_runtime_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir, old_file = extras.DATA_DIR, extras.EVENTS_FILE
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            try:
                item = {"id": "e1", "name": "Тест", "date": "2027-01-01", "time": "00:00", "icon": "gift"}
                for raw, expected in (({"active": False, "items": [item]}, 8),
                                      ({"active": False, "duration": 3, "items": [item]}, 5),
                                      ({"active": False, "duration": 99, "items": [item]}, 60),
                                      ({"active": False, "duration": 12, "items": [item]}, 12)):
                    with self.subTest(raw=raw.get("duration")):
                        extras.EVENTS_FILE.write_text(json.dumps(raw), encoding="utf-8")
                        st = extras.load_events()
                        self.assertEqual(st["duration"], expected)
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_dir, old_file

    def test_short_title_is_static_for_screen_interval(self):
        for duration in (5, 8, 12):
            cfg = dict(self.cfg, duration=duration)
            with self.subTest(duration=duration):
                self.assertEqual(extras.event_title_duration(self.event, cfg), float(duration))
                media = extras.build_event_title_only_media(self.event, cfg, False, "ru")
                frames, delays = self._frames_delays(media["gif"])
                self.assertAlmostEqual(sum(delays) / 1000.0, float(duration), delta=0.05)
                self.assertEqual(len({fr.tobytes() for fr in frames}), 1)
                self.assertEqual(frames[-1].tobytes(), extras.render_event_title_frame(self.event, cfg).tobytes())

    def test_long_title_duration_is_full_travel_and_disappearance(self):
        for name in ("Новый год", "Рождество", "Долгий праздник"):
            event = dict(self.event, name=name)
            tw = extras.event_title_mask(self.cfg, name).width
            with self.subTest(name=name):
                self.assertGreater(tw, extras.W)
                expected = (extras.W + tw + 4) / 20.0
                self.assertAlmostEqual(extras.event_title_duration(event, self.cfg), expected, places=6)
                media = extras.build_event_title_only_media(event, self.cfg, False, "ru")
                frames, delays = self._frames_delays(media["gif"])
                self.assertAlmostEqual(sum(delays) / 1000.0, expected, delta=0.03)
                self.assertIsNone(frames[0].getbbox(), "long title must start fully off the right edge")
                self.assertIsNone(frames[-1].getbbox(), "long title must finish fully off the left edge")
                lit_frames = [fr for fr in frames if fr.getbbox() is not None]
                self.assertTrue(lit_frames)
                # It actually enters from the right and leaves through the left edge.
                first_lit = lit_frames[0]
                last_lit = lit_frames[-1]
                first_xs = [x for x in range(extras.W) if any(first_lit.getpixel((x, y)) != (0, 0, 0) for y in range(extras.H))]
                last_xs = [x for x in range(extras.W) if any(last_lit.getpixel((x, y)) != (0, 0, 0) for y in range(extras.H))]
                self.assertGreater(max(first_xs), extras.W - 4)
                self.assertLess(min(last_xs), 4)

    def test_days_screen_holds_interval_and_scrolls_to_full_disappearance(self):
        event = dict(self.event, name="Долгий праздник")
        cfg5 = dict(self.cfg, duration=5)
        cfg8 = dict(self.cfg, duration=8)
        # Static short term: exactly the configured screen interval, centered.
        self.assertEqual(extras.event_days_screen_duration(event, cfg8, 7, False, "ru"), 8.0)
        static = extras.build_event_days_screen_media(event, cfg8, 7, False, "ru", hold_tail=False)
        frames, delays = self._frames_delays(static["gif"])
        self.assertAlmostEqual(sum(delays) / 1000.0, 8.0, delta=0.05)
        self.assertEqual(frames[-1].tobytes(), extras._event_days_frame(event, cfg8, 7, False, "ru").tobytes())
        # Long scrolling term: configured interval or the full exit, whichever is longer.
        for days, term in ((21, "21 день"), (365, "365 дней")):
            with self.subTest(days=days):
                mask = extras.event_text_mask(cfg5, term)
                scroll_s = (extras.EVENT_TERM_W + mask.width + 4) / 20.0
                dur = extras.event_days_screen_duration(event, cfg5, days, False, "ru")
                self.assertAlmostEqual(dur, max(5.0, scroll_s), places=6)
                media = extras.build_event_days_screen_media(event, cfg5, days, False, "ru", hold_tail=False)
                frames, delays = self._frames_delays(media["gif"])
                self.assertAlmostEqual(sum(delays) / 1000.0, dur, delta=0.05)
                self.assertTrue(self._blank_text_region(frames[0]))
                self.assertTrue(self._blank_text_region(frames[-1]))

    def _frames_delays(self, raw: bytes):
        im = Image.open(io.BytesIO(raw))
        frames, delays = [], []
        for i in range(getattr(im, "n_frames", 1)):
            im.seek(i)
            frames.append(im.convert("RGB").copy())
            delays.append(int(im.info.get("duration", 0) or 0))
        return frames, delays

    def _blank_text_region(self, frame: Image.Image) -> bool:
        for y in range(extras.H):
            for x in range(extras.EVENT_TERM_X0, extras.W):
                if frame.getpixel((x, y)) != (0, 0, 0):
                    return False
        return True


class EventUiOrderTest(unittest.TestCase):
    def test_event_row_markup_order(self):
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        start = js.index("function evRender()")
        end = js.index("enhanceColorPickers(box);", start)
        row = js[start:end]
        name_pos = row.index('data-ev-f="name"')
        icon_pos = row.index('data-ev-f="icon"')
        date_pos = row.index('data-ev-f="date"')
        time_pos = row.index('data-ev-f="time"')
        badge_pos = row.index("data-ev-badge=")
        self.assertLess(name_pos, icon_pos)
        self.assertLess(icon_pos, date_pos)
        self.assertLess(date_pos, time_pos)
        self.assertLess(time_pos, badge_pos)

    def test_js_day_plural_helper_matches_python(self):
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function evDaysText(n)", js)
        self.assertIn("word = 'день'", js)
        self.assertIn("word = 'дня'", js)
        self.assertIn("word = 'дней'", js)
        self.assertIn("a === 1 ? ' day' : ' days'", js)

    def test_i18n_full_day_forms(self):
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('["^1\\\\s+день$", "1 day"]', i18n)
        self.assertIn('["^(\\\\d+)\\\\s+дня$", "$1 days"]', i18n)
        self.assertIn('["^(\\\\d+)\\\\s+дней$", "$1 days"]', i18n)


if __name__ == "__main__":
    unittest.main()

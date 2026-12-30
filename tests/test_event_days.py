"""Regression tests for event day pluralization and event display order."""
from __future__ import annotations

import io
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

from app import extras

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

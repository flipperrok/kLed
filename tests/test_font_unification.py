"""System-wide single pixel face tests: TerminusPixel16-Bold with size-only scaling."""
from __future__ import annotations

import io
import unittest
from datetime import datetime

from PIL import Image

from app import clocks, extras, fonts as kfonts, imaging, splash, status_presets, timers, weather
from app.fonts import resolve_strike

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
CANONICAL_PIXEL = str(ROOT / "fonts" / "TerminusPixel16-Bold.ttf")
CANONICAL_THIN = str(ROOT / "fonts" / "TerminusPixel16-Medium.ttf")


class CanonicalFontFaceTest(unittest.TestCase):
    def test_pixel_face_is_single_file_for_every_size(self):
        for size in range(8, 17):
            with self.subTest(size=size):
                path, eff, is_pixel = resolve_strike("pixel", size, panel_h=16)
                self.assertEqual(path, CANONICAL_PIXEL)
                self.assertEqual(eff, size)
                self.assertTrue(is_pixel)

    def test_pixel_thin_face_is_single_file_for_every_size(self):
        for size in range(8, 17):
            with self.subTest(size=size):
                path, eff, is_pixel = resolve_strike("pixel_thin", size, panel_h=16)
                self.assertEqual(path, CANONICAL_THIN)
                self.assertEqual(eff, size)
                self.assertTrue(is_pixel)

    def test_pixel_no_longer_falls_back_to_press_start_for_small_sizes(self):
        mask = kfonts.render_strip_mask("7 дней", size=8, font_key="pixel", panel_h=16)
        font_file, eff, _ = resolve_strike("pixel", 8, panel_h=16)
        rows = kfonts.rasterize_glyph_rows("7 дней", size=8, font_path="pixel", panel_h=16)
        self.assertEqual(font_file, CANONICAL_PIXEL)
        self.assertEqual(eff, 8)
        self.assertTrue(mask.width > 0 and rows)

    def test_all_surfaces_render_nonblank_in_canonical_face(self):
        now = datetime(2026, 12, 30, 12, 34, 56)
        frames = {
            "clock_minimal": clocks.render_frame("minimal", now),
            "clock_seconds": clocks.render_frame("seconds", now),
            "clock_weekday_ru": clocks.render_frame("weekday", now, lang="ru"),
            "clock_weekday_en": clocks.render_frame("weekday", now, lang="en"),
            "timer": timers.render_running(1500, 3600),
            "pomo_timer": status_presets.render_timer_page(1500),
            "preset": status_presets.render_status_frame("ЗАНЯТ", "ff453a"),
            "weather": weather._render_frame("snow", 0, temp_text="-12°"),
            "weather_range": weather._render_frame("snow", 0, range_segs=[("-5°", weather.RANGE_HI), ("/", weather.RANGE_SEP), ("-18°", weather.RANGE_LO)]),
            "splash": splash.build_frames()[0],
            "splash_offline": Image.open(io.BytesIO(splash.build_offline_png())).convert("RGB"),
            "text_preview": Image.open(io.BytesIO(imaging.text_preview_png("Новый год", "ffb020", 64, 16))).convert("RGB"),
            "finance": extras.render_finance_frame({"code": "USD", "type": "currency"}, 92.45, 0.5, False),
            "reminder": extras._reminder_frame({"text": "Позвонить", "color": "ffb020"}, 0, False),
            "alarm": extras.alarm_frame("horizon", 0.5, "07:00"),
        }
        for name, frame in frames.items():
            with self.subTest(surface=name):
                self.assertEqual(frame.size, (64, 16))
                self.assertIsNotNone(frame.getbbox(), name)

    def test_splash_text_uses_canonical_face_mask(self):
        mask, tx, tw = splash._text_mask(64, 16, "ОНЛАЙН")
        expected = kfonts.render_strip_mask("ОНЛАЙН", size=14, font_key="pixel", panel_h=16)
        self.assertEqual(tw, expected.width)
        self.assertEqual(tx, 15)
        self.assertLessEqual(tx + tw, 64)


if __name__ == "__main__":
    unittest.main()

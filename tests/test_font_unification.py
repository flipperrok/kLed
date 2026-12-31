"""System-wide fixed 16 px TerminusPixel16-Bold tests and legacy font normalisation."""
from __future__ import annotations

import io
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

from app import clocks, extras, fonts as kfonts, imaging, splash, status_presets, timers, weather, ha_mqtt
from app.fonts import resolve_strike

ROOT = Path(__file__).resolve().parent.parent
CANONICAL_PIXEL = str(ROOT / "fonts" / "TerminusPixel16-Bold.ttf")
LEGACY_FONTS = ("pixel_thin", "arcade", "bold", "regular", "narrow", "micro_font", "unknown", "")


class CanonicalFontFaceTest(unittest.TestCase):
    def test_only_one_font_option_is_exposed(self):
        self.assertEqual(kfonts.FONT_OPTIONS, [{"id": "pixel", "name": "Пиксельный"}])
        self.assertEqual(kfonts.FONT_IDS, ("pixel",))
        self.assertEqual(kfonts.DEFAULT_FONT, "pixel")
        self.assertEqual(list(kfonts.FONT_CANDIDATES.keys()), ["pixel"])
        fonts = kfonts.available_fonts()
        self.assertEqual([f["id"] for f in fonts], ["pixel"])
        self.assertEqual(fonts[0]["path"], CANONICAL_PIXEL)

    def test_legacy_font_ids_and_paths_normalize_to_pixel(self):
        for legacy in LEGACY_FONTS + (None,):
            with self.subTest(legacy=legacy):
                self.assertEqual(kfonts.normalize_font(legacy), "pixel")
                self.assertEqual(kfonts.resolve_font(legacy), CANONICAL_PIXEL)
        # Even an explicit path to another bundled font is ignored.
        medium = ROOT / "fonts" / "TerminusPixel16-Medium.ttf"
        if medium.is_file():
            self.assertEqual(kfonts.resolve_font(str(medium)), CANONICAL_PIXEL)

    def test_resolve_strike_is_always_canonical_16px(self):
        for key in ("pixel",) + LEGACY_FONTS:
            for size in (6, 8, 10, 12, 14, 16, 20, 32):
                with self.subTest(key=key, size=size):
                    path, eff, is_pixel = resolve_strike(key, size, panel_h=16)
                    self.assertEqual(path, CANONICAL_PIXEL)
                    self.assertEqual(eff, 16)
                    self.assertTrue(is_pixel)

    def test_render_and_fit_never_shrink_or_swap_face(self):
        text = "Очень длинная строка для проверки"
        base = kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16)
        for size in (8, 10, 12, 14, 16, 20):
            for key in ("pixel", "arcade", "pixel_thin", "bold", "regular"):
                with self.subTest(size=size, key=key):
                    m = kfonts.render_strip_mask(text, size=size, font_key=key, panel_h=16)
                    self.assertEqual(m.size, base.size)
                    self.assertEqual(m.tobytes(), base.tobytes())
        self.assertEqual(kfonts.candidate_sizes_for_fit("pixel"), [16])
        self.assertEqual(kfonts.candidate_sizes_for_fit("arcade"), [16])
        fitted = kfonts.fit_strip_mask(text, font_key="arcade", max_w=64, panel_h=16)
        self.assertEqual(fitted.width, base.width)
        self.assertGreater(fitted.width, 64)

    def test_no_other_bundled_font_names_are_referenced(self):
        banned = ("PressStart2P", "DejaVuSans", "TerminusPixel12", "TerminusPixel14",
                  "TerminusPixel16-Medium", "pixel_thin", "arcade", "micro_font")
        for folder in ("app", "bridge"):
            for path in (ROOT / folder).glob("*.py"):
                src = path.read_text(encoding="utf-8")
                for token in banned:
                    # tests assert the absence of actual font selection/usage code
                    self.assertNotIn(f'"{token}"', src, f"{token} referenced in {path}")
                    self.assertNotIn(f"'{token}'", src, f"{token} referenced in {path}")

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
            "text_preview": Image.open(io.BytesIO(imaging.text_preview_png("OK", "ffb020", 64, 16))).convert("RGB"),
            "finance": extras.render_finance_frame({"code": "USD", "type": "currency"}, 92.45, 0.5, False),
            "reminder": extras._reminder_frame({"text": "1 день", "color": "ffb020"}, 0, False),
            "alarm": extras.alarm_frame("horizon", 0.5, "07:00"),
            "sensor": ha_mqtt.render_sensor_card_frame({"icon": "home", "line1_value": "23°", "line2_value": "45%"}),
        }
        for name, frame in frames.items():
            with self.subTest(surface=name):
                self.assertEqual(frame.size, (64, 16))
                self.assertIsNotNone(frame.getbbox(), name)

    def test_splash_text_uses_canonical_face_mask(self):
        mask, tx, tw = splash._text_mask(64, 16, "ОНЛАЙН")
        expected = kfonts.render_strip_mask("ОНЛАЙН", size=16, font_key="pixel", panel_h=16)
        self.assertEqual(tw, expected.width)
        self.assertEqual(tx, 15)
        self.assertLessEqual(tx + tw, 64)
        tmp = Image.new("L", (64, 16), 0)
        tmp.paste(expected, (tx, 0))
        self.assertEqual(mask.tobytes(), tmp.tobytes())

    def test_events_and_reminders_ignore_legacy_fonts(self):
        cfg = {"font": "arcade", "color": "ffb020", "duration": 5}
        self.assertEqual(extras.event_text_style(cfg), ("pixel", 16))
        self.assertEqual(
            extras.event_text_mask(cfg, "1298 дней").tobytes(),
            kfonts.render_strip_mask("1298 дней", size=16, font_key="pixel", panel_h=16).tobytes(),
        )
        item = {"text": "Позвонить", "font": "arcade", "color": "ffb020"}
        self.assertEqual(
            extras._reminder_mask(item).tobytes(),
            kfonts.render_strip_mask("Позвонить", size=16, font_key="pixel", panel_h=16).tobytes(),
        )

    def test_clock_and_timer_pixels_use_fixed_16px_tabular_digits(self):
        now = datetime(2026, 12, 30, 12, 34, 56)
        col = (0, 255, 136)
        for style, expected_text, colon_pad in (
            ("minimal", "12:34", 3),
            ("seconds", "12:34:56", 2),
            ("weekday", "WED 12:34", 2),
            ("secondsbar", "12:34:56", 2),
            ("blink", "12:34", 3),
            ("daybar", "12:34", 2),
        ):
            with self.subTest(style=style):
                img = Image.new("RGB", (64, 16), (0, 0, 0))
                y_top = 3 if style in ("minimal", "seconds", "weekday", "blink") else 1
                clocks._draw_tabular(img, expected_text, 16, y_top, col, colon_pad=colon_pad)
                if style in ("secondsbar", "daybar"):
                    d = ImageDraw.Draw(img)
                    d.rectangle([2, 13, 61, 14], fill=clocks._dim(col, 0.25))
                    frac = (now.hour * 3600 + now.minute * 60 + now.second) / 86400.0
                    end = 2 + max(1, int(round((64 - 5) * frac)))
                    d.rectangle([2, 13, end, 14], fill=col)
                got = clocks.render_frame(style, now, lang="en")
                self.assertEqual(got.tobytes(), img.tobytes())

    def test_preset_and_timer_pages_use_fixed_16px_face(self):
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        mask = kfonts.render_strip_mask("ЗАНЯТ", size=16, font_key="pixel", panel_h=16)
        kfonts.paste_strip(img, mask, (64 - mask.width) // 2, (255, 69, 58))
        self.assertEqual(status_presets.render_status_frame("ЗАНЯТ", "ff453a").tobytes(), img.tobytes())

        timer = Image.new("RGB", (64, 16), (0, 0, 0))
        clocks._draw_tabular(timer, "25:00", 16, 1, (255, 69, 58), colon_pad=3)
        d = ImageDraw.Draw(timer)
        d.rectangle([2, 13, 61, 14], fill=(71, 19, 16))
        d.rectangle([2, 13, 61, 14], fill=(255, 69, 58))
        self.assertEqual(timers.render_running(1500, 1500, "ff453a").tobytes(), timer.tobytes())

        pomo = Image.new("RGB", (64, 16), (0, 0, 0))
        clocks._draw_tabular(pomo, "25:00", 16, 3, (255, 69, 58), colon_pad=3)
        self.assertEqual(status_presets.render_timer_page(1500, "ff453a").tobytes(), pomo.tobytes())

    def test_weather_temperature_uses_compact_14px_canonical_face(self):
        # Weather keeps the v0.17.3 compact 14 px temperature / 12 px range strikes
        # of TerminusPixel16-Bold and is centred without scrolling.
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        img.paste(weather.weather_icon("snow", 0), (0, 0))
        px = img.load()
        text = "-12°"
        glyphs, _, _ = weather._crop_1bit_glyphs(text, 14)
        _, d_top, d_bot = weather._crop_1bit_glyphs("0", 14)
        origin_y = (16 - (d_bot - d_top)) // 2 - d_top
        tw = sum(len(rows[0]) for rows, _ in glyphs) + max(0, len(glyphs) - 1)
        x = 18 + max(0, (45 - tw) // 2)
        for rows, ctop in glyphs:
            gw = len(rows[0])
            for ry, row in enumerate(rows):
                dy = origin_y + ctop + ry
                if 0 <= dy < 16:
                    for rx, bit in enumerate(row):
                        if bit and 17 <= x + rx < 63:
                            px[x + rx, dy] = (255, 255, 255)
            x += gw + 1
        self.assertEqual(weather._render_frame("snow", 0, temp_text=text).tobytes(), img.tobytes())
        # Unlike the 16 px system strike, the compact weather temperature is smaller.
        m16 = kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16)
        self.assertGreater(m16.width, tw)

    def test_reminder_text_uses_canonical_16px_mask(self):
        item = {"text": "1 день", "color": "ffb020"}
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        bell = extras._icon_12_bell(False)
        img.paste(bell, (1, 2), bell)
        mask = kfonts.render_strip_mask("1 день", size=16, font_key="pixel", panel_h=16)
        x = 15 + (49 - mask.width) // 2
        kfonts.paste_strip(img, mask, x, (255, 176, 32), clip_x0=15, clip_x1=64)
        self.assertEqual(extras._reminder_frame(item, 0, False).tobytes(), img.tobytes())

    def test_text_preview_uses_canonical_16px_mask_without_shrinking(self):
        png = imaging.text_preview_png("OK", "ffb020", 64, 16)
        got = Image.open(io.BytesIO(png)).convert("RGB")
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        mask = kfonts.render_strip_mask("OK", size=16, font_key="pixel", panel_h=16)
        kfonts.paste_strip(img, mask, max(1, (64 - mask.width) // 2), (255, 176, 32), clip_x0=1, clip_x1=64)
        self.assertEqual(got.tobytes(), img.tobytes())

    def test_legacy_strike_requests_inside_clocks_are_fixed_16(self):
        self.assertEqual(clocks._strike_metrics(12), clocks._strike_metrics(16))
        self.assertEqual(clocks._strike_metrics(14), clocks._strike_metrics(16))
        self.assertEqual(clocks._glyph_mask(14, "0")[0].tobytes(), clocks._glyph_mask(16, "0")[0].tobytes())
        self.assertFalse(hasattr(extras, "micro_font"))


if __name__ == "__main__":
    unittest.main()

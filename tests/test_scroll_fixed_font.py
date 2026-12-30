"""Long-line scrolling tests: one fixed 16 px face, no shrinking, only astro/eco keep 5x6."""
from __future__ import annotations

import io
import re
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

from app import astro, eco, extras, fonts as kfonts, ha_mqtt, imaging, status_presets, weather
from bridge import textfx

ROOT = Path(__file__).resolve().parent.parent


def _gif_frames(raw: bytes) -> list[Image.Image]:
    im = Image.open(io.BytesIO(raw))
    frames = []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        frames.append(im.convert("RGB").copy())
    return frames


class ScrollOffsetTest(unittest.TestCase):
    def test_scroll_offsets_reveal_full_line_and_return(self):
        offsets = kfonts.scroll_offsets(120, 64, frame_ms=100, speed=20)
        self.assertEqual(offsets[0], 0)
        self.assertEqual(max(offsets), 120 - 64)
        self.assertEqual(offsets[-1], offsets[1])
        self.assertEqual(kfonts.scroll_offsets(40, 64), [0])

    def test_pingpong_offset_is_bounded(self):
        span = 30
        for t in (0.0, 0.1, 0.75, 1.5, 3.0, 10.0):
            self.assertGreaterEqual(kfonts.pingpong_offset(span, t), 0)
            self.assertLessEqual(kfonts.pingpong_offset(span, t), span)


class TextScrollTest(unittest.TestCase):
    def test_text_glyphs_always_fixed_16_and_auto_scroll_frames_vary(self):
        text = "Очень длинное сообщение для панели"
        rows16 = kfonts.rasterize_glyph_rows(text, size=16, font_path="pixel", panel_h=16)
        rows12 = kfonts.rasterize_glyph_rows(text, size=12, font_path="arcade", panel_h=16)
        self.assertEqual(rows12, rows16)

        class G:
            def __init__(self, r):
                self.rows = r

            @property
            def width(self):
                return len(self.rows[0]) if self.rows else 0

        glyphs = [G(r) for r in rows16]
        frames, interval, tw = textfx.build_frames("scroll_left", glyphs, 64, 16, (255, 255, 255), speed=25)
        self.assertEqual(tw, kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16).width)
        self.assertGreater(tw, 64)
        self.assertGreater(len(frames), 2)
        self.assertGreater(len({fr.tobytes() for fr in frames}), 2)
        self.assertGreater(interval, 0)

    def test_text_preview_does_not_truncate_or_shrink_long_text(self):
        text = "Очень длинная строка для превью"
        png = imaging.text_preview_png(text, "ffb020", 64, 16)
        got = Image.open(io.BytesIO(png)).convert("RGB")
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        mask = kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16)
        self.assertGreater(mask.width, 64)
        kfonts.paste_strip(img, mask, 1, (255, 176, 32), clip_x0=1, clip_x1=64)
        self.assertEqual(got.tobytes(), img.tobytes())


class ReminderScrollTest(unittest.TestCase):
    def test_long_reminder_scrolls_at_fixed_16(self):
        item = {"text": "Купить хлеб и молоко", "color": "ffb020"}
        mask = extras._reminder_mask(item)
        self.assertEqual(mask.width, kfonts.render_strip_mask(item["text"], size=16, font_key="pixel", panel_h=16).width)
        self.assertGreater(mask.width, 49)
        media = extras.build_reminder_media(item)
        frames = _gif_frames(media["gif"])
        self.assertGreater(len(frames), 12)
        self.assertGreater(len({fr.tobytes() for fr in frames}), 2)
        self.assertNotEqual(
            extras._reminder_frame(item, 0, False).tobytes(),
            extras._reminder_frame(item, 20, False).tobytes(),
        )

    def test_short_reminder_stays_centered(self):
        item = {"text": "1 день", "color": "ffb020"}
        mask = extras._reminder_mask(item)
        self.assertLessEqual(mask.width, 49)
        frame = extras._reminder_frame(item, 0, False)
        tail = extras._reminder_frame(item, 20, False)
        # Text does not move; only the bell shakes.
        self.assertEqual(frame.crop((15, 0, 64, 16)).tobytes(), tail.crop((15, 0, 64, 16)).tobytes())


class PresetScrollTest(unittest.TestCase):
    def test_long_preset_text_scrolls_instead_of_shrinking(self):
        text = "СООБЩЕНИЕ"
        mask = kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16)
        self.assertGreater(mask.width, 64)
        self.assertTrue(status_presets.text_fits(text))
        a = status_presets.render_status_frame(text, "ff453a", "static", 0, 0.0)
        b = status_presets.render_status_frame(text, "ff453a", "static", 0, 0.9)
        self.assertNotEqual(a.tobytes(), b.tobytes())
        gif = status_presets.build_status_gif(text, "ff453a", "static", 0)
        frames = _gif_frames(gif)
        self.assertGreater(len(frames), 1)
        self.assertGreater(len({fr.tobytes() for fr in frames}), 1)

    def test_short_status_stays_single_centered_frame(self):
        gif = status_presets.build_status_gif("ЗАНЯТ", "ff453a", "static", 0)
        self.assertEqual(len(_gif_frames(gif)), 1)

    def test_preset_timer_page_wider_than_panel_scrolls(self):
        img0 = status_presets.render_timer_page(1500, w=32, scroll_t=0.0)
        img1 = status_presets.render_timer_page(1500, w=32, scroll_t=0.25)
        self.assertNotEqual(img0.tobytes(), img1.tobytes())


class WeatherScrollTest(unittest.TestCase):
    def test_range_keeps_degrees_and_scrolls_full_line(self):
        segs = weather._range_segs(-12, -18)
        self.assertEqual([s for s, _ in segs], ["−12°", "/", "−18°"])
        strip = weather._range_strip(segs)
        media = weather.build_media(
            {"current": {"icon": "snow", "temp": -12},
             "daily": {"icon": "snow", "tmax": -12, "tmin": -18}},
            screen_sec=8,
        )
        frames = _gif_frames(media["gif"])
        half = frames[len(frames) // 2:]
        # In screen B the weather icon lives at x=0..15; text area x=18..62 must move.
        crops = {fr.crop((18, 0, 63, 16)).tobytes() for fr in half}
        self.assertGreater(len(crops), 1)
        self.assertGreaterEqual(strip.width, 1)

    def test_extreme_temperature_and_range_scroll_without_shrinking(self):
        segs = weather._range_segs(-99, -99)
        self.assertEqual([s for s, _ in segs], ["−99°", "/", "−99°"])
        self.assertGreater(weather._range_strip(segs).width, weather.WEATHER_TEXT_W)
        self.assertGreater(
            kfonts.render_strip_mask("+10000°", size=16, font_key="pixel", panel_h=16).width,
            weather.WEATHER_TEXT_W,
        )
        media = weather.build_media(
            {"current": {"icon": "snow", "temp": 10000},
             "daily": {"icon": "snow", "tmax": -99, "tmin": -99}},
            screen_sec=4,
        )
        frames = _gif_frames(media["gif"])
        per = len(frames) // 2
        temp_crops = {fr.crop((18, 0, 63, 16)).tobytes() for fr in frames[:per]}
        range_crops = {fr.crop((18, 0, 63, 16)).tobytes() for fr in frames[per:]}
        self.assertGreater(len(temp_crops), 1)
        self.assertGreater(len(range_crops), 1)


class NotifyAndSensorScrollTest(unittest.TestCase):
    def test_long_notification_scrolls_in_fixed_16(self):
        text = "Очень длинное уведомление для проверки прокрутки"
        media = ha_mqtt.build_notify_media({"text": text, "icon": "bell", "color": "ffb020", "duration": 6})
        frames = _gif_frames(media["gif"])
        self.assertGreater(len(frames), 16)
        self.assertGreater(len({fr.crop((15, 0, 64, 16)).tobytes() for fr in frames}), 2)

    def test_sensor_card_long_values_scroll_in_fixed_16(self):
        card = {"icon": "home", "line1_value": "23.5°", "line2_value": "45% влажности"}
        media = ha_mqtt.build_sensor_media(card)
        self.assertTrue(media["scrolls"])
        frames = _gif_frames(media["gif"])
        self.assertGreater(len(frames), 1)
        self.assertGreater(len({fr.tobytes() for fr in frames}), 1)
        short = {"icon": "home", "line1_value": "23°", "line2_value": ""}
        smedia = ha_mqtt.build_sensor_media(short)
        self.assertFalse(smedia["scrolls"])
        self.assertEqual(smedia["frames"], 1)


class FinanceScrollTest(unittest.TestCase):
    def test_long_finance_line_scrolls_and_fitting_line_is_static(self):
        item = {"code": "USD", "type": "currency"}
        media = extras.build_finance_media(item, 92.45, 0.5, False)
        self.assertTrue(media["scrolls"])
        frames = _gif_frames(media["gif"])
        self.assertGreater(len(frames), 1)
        self.assertGreater(len({fr.tobytes() for fr in frames}), 1)
        only = extras.build_finance_media(item, None, None, False)
        self.assertFalse(only["scrolls"])
        self.assertEqual(only["frames"], 1)


class TelemetryTinyFontTest(unittest.TestCase):
    def test_astro_and_eco_tiny_bitmap_is_preserved(self):
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        astro._draw_tiny(img, 19, 1, "1", (255, 255, 255))
        rows = astro.TINY_5X6["1"]
        for ry, row in enumerate(rows):
            for rx, bit in enumerate(row):
                px = img.getpixel((19 + rx, 1 + ry))
                self.assertEqual(px, (255, 255, 255) if bit == "1" else (0, 0, 0))
        im2 = Image.new("RGB", (64, 16), (0, 0, 0))
        eco.draw_5x6(im2, 19, 1, "AQI 42", (255, 255, 255))
        self.assertIsNotNone(im2.getbbox())

    def test_only_astro_and_eco_use_the_5x6_telemetry_bitmap(self):
        for path in (ROOT / "app").glob("*.py"):
            if path.name in ("astro.py", "eco.py"):
                continue
            src = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\bdraw_5x6\s*\(", src), f"draw_5x6 used in {path}")
            self.assertIsNone(re.search(r"\b_draw_tiny\s*\(", src), f"_draw_tiny used in {path}")


if __name__ == "__main__":
    unittest.main()


class AstroFullLabelsScrollTest(unittest.TestCase):
    def _moon(self, frac: float, lang: str) -> dict:
        from datetime import datetime, timedelta, timezone
        ref = datetime(2000, 1, 6, 18, 14, 0, tzinfo=timezone.utc)
        synodic = 29.530588853
        return astro.compute_moon(ref + timedelta(days=frac * synodic), lang)

    def test_moon_phase_labels_are_full_and_not_abbreviated(self):
        banned = ("ЧЕТВ", "РАСТ.", "УБЫВ.", "ПОЛН.", "НОВАЯ", "QTR", "WAXING", "WANING", "FULL")
        for lang in ("ru", "en"):
            for frac in (0.02, 0.10, 0.25, 0.40, 0.50, 0.60, 0.75, 0.90):
                with self.subTest(lang=lang, frac=frac):
                    m = self._moon(frac, lang)
                    label = m["short"]
                    self.assertTrue(label)
                    self.assertNotIn(".", label)
                    for token in banned:
                        self.assertNotIn(token, label)
        self.assertEqual(self._moon(0.02, "ru")["name"], "4-я четверть")
        self.assertEqual(self._moon(0.25, "ru")["name"], "1-я четверть")
        self.assertEqual(self._moon(0.50, "ru")["name"], "2-я четверть")
        self.assertEqual(self._moon(0.75, "ru")["name"], "3-я четверть")
        self.assertEqual(self._moon(0.75, "ru")["short"], "3-я четверть")
        self.assertEqual(self._moon(0.10, "ru")["name"], "Молодая Луна")
        self.assertEqual(self._moon(0.40, "ru")["name"], "Растущая Луна")
        self.assertEqual(self._moon(0.60, "ru")["name"], "Убывающая Луна")
        self.assertEqual(self._moon(0.90, "ru")["name"], "Старая Луна")
        self.assertLess(astro._tiny_text_width("3-я четверть"), astro._tiny_text_width("Последняя четверть"))

    def test_all_russian_label_glyphs_exist_in_5x6_font(self):
        labels = ["4-я четверть", "Молодая Луна", "1-я четверть", "Растущая Луна",
                  "2-я четверть", "Убывающая Луна", "3-я четверть", "Старая Луна",
                  "ПОЛЯРНЫЙ", "ПОЛЯРНАЯ", "ДЕНЬ", "НОЧЬ",
                  "Умеренный", "Возмущённо", "Магнитная буря G1", "Сильная буря G3",
                  "Шторм G4+", "Отличный", "Хороший", "Средний", "Плохой",
                  "Спокойно", "Низкий", "Высокий", "Опасный", "Нет данных"]
        space_astro = astro._tiny_glyph(" ")
        for label in labels:
            for ch in label:
                if ch == " ":
                    continue
                with self.subTest(label=label, ch=ch):
                    self.assertNotEqual(astro._tiny_glyph(ch), space_astro)
                    self.assertNotEqual(eco._glyph_5x6(ch), eco._glyph_5x6(" "))

    def test_i18n_has_short_numbered_quarters(self):
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        for ru, en in (("1-я четверть", "First Quarter"), ("2-я четверть", "Full Moon"),
                       ("3-я четверть", "Last Quarter"), ("4-я четверть", "New Moon")):
            self.assertIn(f'"{ru}": "{en}"', i18n)

    def test_moon_screen_quarter_names_and_long_phase_scroll(self):
        quarter = self._moon(0.75, "ru")
        self.assertEqual(quarter["name"], "3-я четверть")
        self.assertEqual(quarter["short"], "3-я четверть")
        # Short numbered quarter labels replace the long phrase.
        self.assertLess(astro._tiny_text_width("3-я четверть"), astro._tiny_text_width("Последняя четверть"))
        # Intermediate phases remain full and scroll horizontally in 5x6 telemetry.
        label = "Растущая Луна"
        self.assertGreater(astro._tiny_text_width(label), 44)
        summary = {
            "lang": "ru",
            "moon": {"phase": 0.40, "illum": 50, "short": label, "name": label},
        }
        frames = [astro._screen_moon(summary, step) for step in range(60)]
        crops = [fr.crop((19, 9, 63, 15)).tobytes() for fr in frames]
        self.assertGreater(len(set(crops)), 1)
        from app import fonts as kfonts
        offsets = kfonts.scroll_offsets(astro._tiny_text_width(label), 44, frame_ms=astro.FRAME_MS)
        self.assertEqual(max(offsets), astro._tiny_text_width(label) - 44)
        # Numbered quarter labels render and stay readable without abbreviations.
        qframes = [astro._screen_moon({"lang": "ru", "moon": quarter}, step) for step in range(60)]
        self.assertGreater(len({fr.crop((19, 9, 63, 15)).tobytes() for fr in qframes}), 1)

    def test_polar_and_daylight_labels_are_full_and_scroll(self):
        summary = {
            "lang": "ru",
            "sunrise": "—", "sunset": "—", "polar": "polar_day",
            "panel_day": "Полярный день", "panel_delta": "+3 мин", "delta_s": 180,
        }
        src = (ROOT / "app" / "astro.py").read_text(encoding="utf-8")
        self.assertNotIn("ПОЛЯР.", src)
        self.assertGreater(astro._tiny_text_width("ПОЛЯРНЫЙ"), 44)
        self.assertGreater(astro._tiny_text_width("Полярный день"), 44)
        f0 = astro._screen_sun_times(summary, 0)
        f1 = astro._screen_sun_times(summary, 1)
        self.assertNotEqual(f0.crop((19, 1, 63, 7)).tobytes(), f1.crop((19, 1, 63, 7)).tobytes())
        d0 = astro._screen_daylight(summary, 0)
        d1 = astro._screen_daylight(summary, 1)
        self.assertNotEqual(d0.crop((19, 1, 63, 7)).tobytes(), d1.crop((19, 1, 63, 7)).tobytes())


class EcoFullLabelsScrollTest(unittest.TestCase):
    def test_eco_hazard_labels_are_full(self):
        self.assertEqual(eco.classify_uv(4.0, "ru")[1], "Умеренный")
        self.assertEqual(eco.classify_uv(8.5, "ru")[1], "Опасный")
        self.assertEqual(eco.classify_kp(4.5, "ru")[1], "Возмущённо")
        self.assertEqual(eco.classify_kp(5.5, "ru")[1], "Магнитная буря G1")
        self.assertEqual(eco.classify_aqi(30, "ru")[1], "Хороший")
        for fn, val in ((eco.classify_aqi, 30), (eco.classify_uv, 4.0), (eco.classify_kp, 4.5)):
            for lang in ("ru", "en"):
                label = fn(val, lang)[1]
                self.assertNotIn(".", label)
                self.assertNotIn("СРЕДН", label)
                self.assertNotIn("ВОЗМУЩ", label)

    def test_eco_uv_screen_scrolls_full_label(self):
        self.assertGreater(eco._text_width_5x6("Умеренный"), 44)
        summary = {"lang": "ru", "uv": 4.0}
        frames = [eco._screen_uv(summary, step) for step in range(8)]
        crops = [fr.crop((19, 9, 63, 15)).tobytes() for fr in frames]
        self.assertGreater(len(set(crops)), 1)

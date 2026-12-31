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
    """Weather is the one exception to 16 px + scrolling: compact 14/12 px, static and centred."""

    def _compact_width(self, text: str, size: int) -> int:
        gs, _, _ = weather._crop_1bit_glyphs(text, size)
        return sum(len(g[0]) for g, _ in gs) + max(0, len(gs) - 1)

    def test_weather_uses_compact_14_and_12_px_canonical_face(self):
        self.assertEqual(weather.FONT_TEMP_PATH, ROOT / "fonts" / "TerminusPixel16-Bold.ttf")
        self.assertEqual(weather.FONT_RANGE_PATH, ROOT / "fonts" / "TerminusPixel16-Bold.ttf")
        self.assertEqual(weather.WEATHER_TEMP_SIZE, 14)
        self.assertEqual(weather.WEATHER_RANGE_SIZE, 12)
        canonical = str(weather.FONT_TEMP_PATH)
        for ch in "0123456789°−+":
            with self.subTest(ch=ch):
                rows14, top14 = kfonts._char_1bit(canonical, 14, ch)
                got14, got_top14 = weather._crop_1bit_glyphs(ch, weather.WEATHER_TEMP_SIZE)[0][0]
                self.assertEqual(got14, rows14)
                self.assertEqual(got_top14, top14)
                rows12, top12 = kfonts._char_1bit(canonical, 12, ch)
                got12, got_top12 = weather._crop_1bit_glyphs(ch, weather.WEATHER_RANGE_SIZE)[0][0]
                self.assertEqual(got12, rows12)
                self.assertEqual(got_top12, top12)
        # 12 px and 14 px are genuinely smaller strikes of TerminusPixel16-Bold than the 16 px system face.
        self.assertLess(len(kfonts._char_1bit(canonical, 12, "0")[0]), len(kfonts._char_1bit(canonical, 16, "0")[0]))
        self.assertLess(len(kfonts._char_1bit(canonical, 14, "0")[0]), len(kfonts._char_1bit(canonical, 16, "0")[0]))

    def test_normal_range_is_centered_static_and_keeps_degrees(self):
        segs = weather._range_segs(-5, -1)
        self.assertEqual([s for s, _ in segs], ["−5°", "/", "−1°"])
        tw = self._compact_width("".join(s for s, _ in segs), 12)
        self.assertLessEqual(tw, 45)
        media = weather.build_media(
            {"current": {"icon": "snow", "temp": -3},
             "daily": {"icon": "snow", "tmax": -5, "tmin": -1}},
            screen_sec=8,
        )
        frames = _gif_frames(media["gif"])
        per = len(frames) // 2
        # Screen A: temperature text area is static; only the icon animates.
        temp_crops = {fr.crop((18, 0, 64, 16)).tobytes() for fr in frames[:per]}
        self.assertEqual(len(temp_crops), 1)
        # Screen B: max/min text area is static and centred inside x=18..62.
        range_crops = {fr.crop((18, 0, 64, 16)).tobytes() for fr in frames[per:]}
        self.assertEqual(len(range_crops), 1)
        self.assertGreater(len({fr.crop((0, 0, 16, 16)).tobytes() for fr in frames[per:]}), 1)
        frame = frames[per]
        px = frame.load()
        lit_xs = [x for x in range(18, 64) for y in range(16) if px[x, y] != (0, 0, 0)]
        expected_x = 18 + (45 - tw) // 2
        self.assertEqual(min(lit_xs), expected_x)
        self.assertEqual(max(lit_xs) - min(lit_xs) + 1, tw)

    def test_extreme_temperature_and_range_are_static_without_scroll(self):
        # Extreme two-digit ranges drop degree signs to fit, exactly as in v0.17.3.
        segs = weather._range_segs(-99, -99)
        self.assertEqual([s for s, _ in segs], ["−99", "/", "−99"])
        rw = self._compact_width("".join(s for s, _ in segs), 12)
        self.assertLessEqual(rw, 45)
        segs12 = weather._range_segs(-12, -18)
        self.assertEqual([s for s, _ in segs12], ["−12", "/", "−18"])
        self.assertLessEqual(self._compact_width("".join(s for s, _ in segs12), 12), 45)
        # +10000° at 14 px fits the 45 px box (44 px) and never scrolls or clips.
        self.assertEqual(weather.fmt_temp(10000), "+10000°")
        self.assertEqual(self._compact_width(weather.fmt_temp(10000), 14), 44)
        media = weather.build_media(
            {"current": {"icon": "snow", "temp": 10000},
             "daily": {"icon": "snow", "tmax": -99, "tmin": -99}},
            screen_sec=4,
        )
        frames = _gif_frames(media["gif"])
        per = len(frames) // 2
        temp_crops = {fr.crop((18, 0, 64, 16)).tobytes() for fr in frames[:per]}
        range_crops = {fr.crop((18, 0, 64, 16)).tobytes() for fr in frames[per:]}
        self.assertEqual(len(temp_crops), 1)
        self.assertEqual(len(range_crops), 1)
        # Text is centred: 44 px text in the 45 px box starts at x=18.
        px = frames[0].load()
        lit_xs = [x for x in range(18, 64) for y in range(16) if px[x, y] != (0, 0, 0)]
        self.assertEqual(min(lit_xs), 18)
        self.assertEqual(max(lit_xs), 18 + 44 - 1)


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
                  "5ч58м", "58м", "+3м", "−2м", "0м", "+45с", "24ч00м", "00ч00м",
                  "5h58m", "58m", "+3m", "-2m", "0m", "+45s", "24h00m", "00h00m",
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

    def test_compact_day_and_delta_labels_fit_without_scrolling(self):
        # Day length: no spaces, no leading zero, 2-digit minutes; sub-hour days stay compact.
        self.assertEqual(astro.format_day_compact(5 * 3600 + 58 * 60, "ru"), "5ч58м")
        self.assertEqual(astro.format_day_compact(5 * 3600 + 58 * 60, "en"), "5h58m")
        self.assertEqual(astro.format_day_compact(58 * 60 + 30, "ru"), "58м")
        self.assertEqual(astro.format_day_compact(58 * 60 + 30, "en"), "58m")
        self.assertEqual(astro.format_day_compact(0, "ru", "polar_night"), "00ч00м")
        self.assertEqual(astro.format_day_compact(86400, "ru", "polar_day"), "24ч00м")
        self.assertEqual(astro.format_day_compact(0, "en", "polar_night"), "00h00m")
        self.assertEqual(astro.format_day_compact(86400, "en", "polar_day"), "24h00m")
        # Daily delta: compact minutes/seconds, RU uses U+2212 minus, EN uses ASCII hyphen.
        self.assertEqual(astro.format_delta_compact(180, "ru"), "+3м")
        self.assertEqual(astro.format_delta_compact(-120, "ru"), "−2м")
        self.assertEqual(astro.format_delta_compact(0, "ru"), "0м")
        self.assertEqual(astro.format_delta_compact(45, "ru"), "+45с")
        self.assertEqual(astro.format_delta_compact(-45, "ru"), "−45с")
        self.assertEqual(astro.format_delta_compact(180, "en"), "+3m")
        self.assertEqual(astro.format_delta_compact(-120, "en"), "-2m")
        self.assertEqual(astro.format_delta_compact(0, "en"), "0m")
        self.assertEqual(astro.format_delta_compact(45, "en"), "+45s")
        self.assertEqual(astro.format_delta_compact(-45, "en"), "-45s")
        labels = [
            "5ч58м", "58м", "+3м", "−2м", "0м", "+45с", "−45с", "24ч00м", "00ч00м",
            "5h58m", "58m", "+3m", "-2m", "0m", "+45s", "-45s", "24h00m", "00h00m",
        ]
        for label in labels:
            with self.subTest(label=label):
                self.assertLessEqual(astro._tiny_text_width(label), 44)
        for t in ("5ч58м", "5h58m", "24ч00м", "24h00m", "58м", "58m"):
            self.assertLessEqual(astro._tiny_text_width(t), 35)

    def test_summary_day_and_delta_match_compact_panel_labels(self):
        from datetime import timezone
        cases = (
            ({"name": "Москва", "lat": 55.7558, "lon": 37.6173}, "Europe/Moscow", datetime(2026, 12, 30, 12, tzinfo=timezone.utc)),
            ({"name": "Тромсё", "lat": 69.6492, "lon": 18.9553}, "Europe/Oslo", datetime(2026, 12, 21, 12, tzinfo=timezone.utc)),
            ({"name": "Тромсё", "lat": 69.6492, "lon": 18.9553}, "Europe/Oslo", datetime(2026, 6, 21, 12, tzinfo=timezone.utc)),
        )
        wanted = {
            ("ru", "polar_night"): "00ч00м", ("ru", "polar_day"): "24ч00м",
            ("en", "polar_night"): "00h00m", ("en", "polar_day"): "24h00m",
        }
        for city, tz, dt in cases:
            for lang in ("ru", "en"):
                with self.subTest(city=city["name"], date=dt.date(), lang=lang):
                    s = astro.get_summary(city, tz, dt, lang)
                    self.assertEqual(s["day_length"], s["panel_day"])
                    self.assertEqual(s["delta"], s["panel_delta"])
                    self.assertEqual(s["panel_day"], astro.format_day_compact(s["day_length_s"], lang, s["polar"]))
                    self.assertEqual(s["panel_delta"], astro.format_delta_compact(s["delta_s"], lang))
                    self.assertEqual(s["day_length"], wanted.get((lang, s["polar"]), s["day_length"]))
                    self.assertLessEqual(astro._tiny_text_width(s["panel_day"]), 44)
                    self.assertLessEqual(astro._tiny_text_width(s["panel_delta"]), 44)
        moscow = astro.get_summary(cases[0][0], cases[0][1], cases[0][2], "ru")
        self.assertRegex(moscow["panel_day"], r"^\d+ч\d{2}м$")
        self.assertNotIn(" ", moscow["panel_day"])

    def test_daylight_screen_compact_labels_are_static(self):
        src = (ROOT / "app" / "astro.py").read_text(encoding="utf-8")
        self.assertNotIn("ПОЛЯР.", src)
        # Polar sunrise/sunset screen still uses full labels (scrolling only when wider than panel).
        self.assertGreater(astro._tiny_text_width("ПОЛЯРНЫЙ"), 44)
        polar_summary = {
            "lang": "ru", "sunrise": "—", "sunset": "—", "polar": "polar_day",
            "panel_day": "24ч00м", "panel_delta": "0м", "delta_s": 0,
        }
        f0 = astro._screen_sun_times(polar_summary, 0)
        f1 = astro._screen_sun_times(polar_summary, 1)
        self.assertNotEqual(f0.crop((19, 1, 63, 7)).tobytes(), f1.crop((19, 1, 63, 7)).tobytes())
        # Daylight screen rows are compact and static on every animation step.
        summary = {
            "lang": "ru", "sunrise": "—", "sunset": "—", "polar": None,
            "panel_day": "5ч58м", "panel_delta": "+3м", "delta_s": 180,
        }
        frames = [astro._screen_daylight(summary, step) for step in range(8)]
        self.assertEqual(len({fr.crop((19, 0, 64, 16)).tobytes() for fr in frames}), 1)
        self.assertGreater(len({fr.crop((0, 0, 16, 16)).tobytes() for fr in frames}), 1)
        for polar, day, delta in (("polar_day", "24ч00м", "0м"), ("polar_night", "00ч00м", "0м")):
            ps = {"lang": "ru", "sunrise": "—", "sunset": "—", "polar": polar,
                  "panel_day": day, "panel_delta": delta, "delta_s": 0}
            pframes = [astro._screen_daylight(ps, step) for step in range(8)]
            self.assertEqual(len({fr.crop((19, 0, 64, 16)).tobytes() for fr in pframes}), 1)

    def test_i18n_and_hint_use_compact_astro_units(self):
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('"5ч58м / +3м": "5h58m / +3m"', i18n)
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<code>5ч58м / +3м</code>", html)
        self.assertNotIn("07ч01м", html)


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

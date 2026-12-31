"""Static compact layout and scroll policy tests.

Horizontal scrolling in the canonical TerminusPixel16-Bold face is allowed only in
Text, Events, Reminders and HA notifications. Every other surface fits statically
(16 px when it fits, otherwise compact 14/12/10/8 px strikes of the same font), and
all digits/letters/colons keep a clear blank column between glyphs.
"""
from __future__ import annotations

import io
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image

from app import (astro, clocks, eco, extras, fonts as kfonts, ha_mqtt, imaging,
                 splash, status_presets, timers, weather)
from bridge import textfx

ROOT = Path(__file__).resolve().parent.parent


def _gif_frames(raw: bytes) -> list[Image.Image]:
    im = Image.open(io.BytesIO(raw))
    frames = []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        frames.append(im.convert("RGB").copy())
    return frames


def _col_runs(img: Image.Image, x0: int = 0, x1: int = 64, y0: int = 0, y1: int = 16,
              *, min_sum: int = 1) -> list[tuple[int, int]]:
    """Runs of columns containing at least one non-black pixel brighter than ``min_sum``."""
    ink = [
        any(sum(img.getpixel((x, y))) >= min_sum for y in range(y0, y1))
        for x in range(x0, x1)
    ]
    runs: list[tuple[int, int]] = []
    start = None
    for i, lit in enumerate(ink + [False]):
        if lit and start is None:
            start = i
        elif not lit and start is not None:
            runs.append((start + x0, i + x0))
            start = None
    return runs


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
    """Text is one of the four allowed scrolling sections."""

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
    """Reminders are allowed to scroll at fixed 16 px."""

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


class PresetFitTest(unittest.TestCase):
    """Statuses/Pomodoro never scroll: long labels fit with a compact canonical strike."""

    def test_long_preset_text_fits_statically_in_canonical_face(self):
        text = "СООБЩЕНИЕ"
        mask16 = kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16)
        self.assertGreater(mask16.width, 64)
        self.assertTrue(status_presets.text_fits(text))
        a = status_presets.render_status_frame(text, "ff453a", "static", 0, 0.0)
        b = status_presets.render_status_frame(text, "ff453a", "static", 0, 0.9)
        self.assertEqual(a.tobytes(), b.tobytes())
        mask, strike = kfonts.fit_compact_strip_mask(text, 64, sizes=(16, 14, 12, 10, 8),
                                                     font_key="pixel", panel_h=16)
        self.assertEqual(strike, 14)
        self.assertLessEqual(mask.width, 64)
        expected = Image.new("RGB", (64, 16), (0, 0, 0))
        kfonts.paste_strip(expected, mask, (64 - mask.width) // 2, (255, 69, 58))
        self.assertEqual(a.tobytes(), expected.tobytes())
        gif = status_presets.build_status_gif(text, "ff453a", "static", 0)
        frames = _gif_frames(gif)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].tobytes(), a.tobytes())

    def test_short_status_stays_single_centered_16px_frame(self):
        gif = status_presets.build_status_gif("ЗАНЯТ", "ff453a", "static", 0)
        self.assertEqual(len(_gif_frames(gif)), 1)
        img = status_presets.render_status_frame("ЗАНЯТ", "ff453a")
        mask = kfonts.render_strip_mask("ЗАНЯТ", size=16, font_key="pixel", panel_h=16)
        expected = Image.new("RGB", (64, 16), (0, 0, 0))
        kfonts.paste_strip(expected, mask, (64 - mask.width) // 2, (255, 69, 58))
        self.assertEqual(img.tobytes(), expected.tobytes())

    def test_preset_timer_page_is_static_without_scroll(self):
        for remaining in (1500, 3600, 86400):
            with self.subTest(remaining=remaining):
                img0 = status_presets.render_timer_page(remaining, w=64, scroll_t=0.0)
                img1 = status_presets.render_timer_page(remaining, w=64, scroll_t=0.25)
                img2 = status_presets.render_timer_page(remaining, w=64, scroll_t=0.75)
                self.assertEqual(img0.tobytes(), img1.tobytes())
                self.assertEqual(img0.tobytes(), img2.tobytes())
                runs = _col_runs(img0, y1=13)
                text = timers.format_remaining(remaining)
                self.assertEqual(len(runs), len(text))
                for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
                    self.assertGreaterEqual(next_start - prev_end, 1)


class WeatherCompactTest(unittest.TestCase):
    """Weather keeps the v0.17.3 compact 14/12 px canonical face, static and centred."""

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
        runs = _col_runs(frame, x0=18)
        self.assertEqual(len(runs), 7)
        for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
            self.assertGreaterEqual(next_start - prev_end, 1)

    def test_extreme_temperature_and_range_are_static_without_scroll(self):
        segs = weather._range_segs(-99, -99)
        self.assertEqual([s for s, _ in segs], ["−99", "/", "−99"])
        rw = self._compact_width("".join(s for s, _ in segs), 12)
        self.assertLessEqual(rw, 45)
        segs12 = weather._range_segs(-12, -18)
        self.assertEqual([s for s, _ in segs12], ["−12", "/", "−18"])
        self.assertLessEqual(self._compact_width("".join(s for s, _ in segs12), 12), 45)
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
        px = frames[0].load()
        lit_xs = [x for x in range(18, 64) for y in range(16) if px[x, y] != (0, 0, 0)]
        self.assertEqual(min(lit_xs), 18)
        self.assertEqual(max(lit_xs), 18 + 44 - 1)


class NotifyAndSensorTest(unittest.TestCase):
    def test_long_notification_scrolls_in_fixed_16(self):
        """HA notifications are allowed to scroll in the canonical 16 px face."""
        text = "Очень длинное уведомление для проверки прокрутки"
        media = ha_mqtt.build_notify_media({"text": text, "icon": "bell", "color": "ffb020", "duration": 6})
        frames = _gif_frames(media["gif"])
        self.assertGreater(len(frames), 16)
        self.assertGreater(len({fr.crop((15, 0, 64, 16)).tobytes() for fr in frames}), 2)

    def test_sensor_card_values_fit_statically_without_scroll(self):
        for v1, v2 in (("23.5°", "45%"), ("23.5°", "45% влажности"), ("+23.4°C", "CO2 610")):
            card = {"icon": "home", "line1_value": v1, "line2_value": v2}
            with self.subTest(v1=v1, v2=v2):
                media = ha_mqtt.build_sensor_media(card)
                self.assertFalse(media["scrolls"])
                self.assertEqual(media["frames"], 1)
                self.assertEqual(len(_gif_frames(media["gif"])), 1)
                frame = ha_mqtt.render_sensor_card_frame(card)
                self.assertEqual(
                    frame.tobytes(),
                    ha_mqtt.render_sensor_card_frame(card, scroll_offset=20).tobytes(),
                )
                rows = ha_mqtt._sensor_layout(card)
                self.assertLessEqual(len(rows), 2)
                for strip, _row_h in rows:
                    self.assertLessEqual(strip.width, ha_mqtt.SENSOR_TEXT_W)
        short = {"icon": "home", "line1_value": "23°", "line2_value": ""}
        smedia = ha_mqtt.build_sensor_media(short)
        self.assertFalse(smedia["scrolls"])
        self.assertEqual(smedia["frames"], 1)
        # One-line short reading stays 16 px with clear blank columns between glyphs.
        frame = ha_mqtt.render_sensor_card_frame(
            {"icon": "home", "line1_value": "23.5°", "line2_value": "45%"}
        )
        runs = _col_runs(frame, x0=ha_mqtt.SENSOR_TEXT_X0)
        self.assertEqual(len(runs), 8)
        for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
            self.assertGreaterEqual(next_start - prev_end, 1)


class FinanceFitTest(unittest.TestCase):
    def test_long_finance_line_fits_statically_and_fitting_line_is_static(self):
        item = {"code": "USD", "type": "currency"}
        media = extras.build_finance_media(item, 92.45, 0.5, False)
        self.assertFalse(media["scrolls"])
        self.assertEqual(media["frames"], 1)
        self.assertEqual(len(_gif_frames(media["gif"])), 1)
        frame = extras.render_finance_frame(item, 92.45, 0.5, False)
        self.assertEqual(frame.tobytes(), extras.render_finance_frame(item, 92.45, 0.5, False, scroll_offset=30).tobytes())
        strip, _size = extras._finance_layout(item, 92.45, 0.5, False)
        self.assertLessEqual(strip.width, 64)
        expected = Image.new("RGB", (64, 16), (0, 0, 0))
        expected.paste(strip, ((64 - strip.width) // 2, 0))
        self.assertEqual(frame.tobytes(), expected.tobytes())
        # Large crypto value uses a compact canonical strike and still fits 64 px.
        crypto = {"code": "BTC", "type": "crypto"}
        cmedia = extras.build_finance_media(crypto, 123456.78, -2.3, False)
        self.assertFalse(cmedia["scrolls"])
        self.assertEqual(cmedia["frames"], 1)
        cstrip, csize = extras._finance_layout(crypto, 123456.78, -2.3, False)
        self.assertIn(csize, extras.FINANCE_SIZES)
        self.assertLessEqual(cstrip.width, 64)
        only = extras.build_finance_media(item, None, None, False)
        self.assertFalse(only["scrolls"])
        self.assertEqual(only["frames"], 1)


class ClockAndTimerStaticTest(unittest.TestCase):
    def test_clocks_are_static_and_characters_are_separated(self):
        now = datetime(2026, 12, 30, 12, 34, 56)
        for style in clocks.CLOCK_IDS:
            for lang in ("ru", "en"):
                with self.subTest(style=style, lang=lang):
                    a = clocks.render_frame(style, now, lang=lang, scroll_t=0.0)
                    b = clocks.render_frame(style, now, lang=lang, scroll_t=0.7)
                    self.assertEqual(a.tobytes(), b.tobytes())
                    runs = _col_runs(a, y0=0, y1=13)
                    expected = 8 if style in ("seconds", "secondsbar") else 5
                    if style == "weekday":
                        expected = 7 if lang == "ru" else 8
                    self.assertEqual(len(runs), expected)
                    for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
                        self.assertGreaterEqual(next_start - prev_end, 1)

    def test_timer_is_static_and_digits_are_separated(self):
        a = timers.render_running(1500, 1500, scroll_t=0.0)
        b = timers.render_running(1500, 1500, scroll_t=0.8)
        self.assertEqual(a.tobytes(), b.tobytes())
        runs = _col_runs(a, y1=13)
        self.assertEqual(len(runs), 5)
        for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
            self.assertGreaterEqual(next_start - prev_end, 1)

    def test_alarm_digits_have_clear_gaps(self):
        img = Image.new("RGB", (64, 16), (0, 0, 0))
        extras._draw_alarm_digits(img, "07:00", (255, 255, 255))
        runs = _col_runs(img, min_sum=300)
        self.assertEqual(len(runs), 5)
        for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
            self.assertGreaterEqual(next_start - prev_end, 1)
        self.assertLessEqual(max(end for _, end in runs), 63)


class SplashStaticTest(unittest.TestCase):
    def test_splash_text_fits_and_has_separated_glyphs(self):
        for text, centered in (("ОНЛАЙН", False), ("ОФФЛАЙН", True)):
            mask, tx, tw = splash._text_mask(64, 16, text, centered=centered)
            self.assertLessEqual(tx + tw, 64)
            runs = []
            cols = [any(mask.getpixel((x, y)) > 90 for y in range(16)) for x in range(64)]
            start = None
            for i, lit in enumerate(cols + [False]):
                if lit and start is None:
                    start = i
                elif not lit and start is not None:
                    runs.append((start, i))
                    start = None
            self.assertEqual(len(runs), len(text))
            for (_, prev_end), (next_start, _) in zip(runs, runs[1:]):
                self.assertGreaterEqual(next_start - prev_end, 1)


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


class GlyphSpacingTest(unittest.TestCase):
    """Every compact/fixed strip keeps at least one blank column between glyphs."""

    def _assert_gaps(self, mask, size, text):
        font_file = kfonts.resolve_font("pixel")
        glyphs = kfonts._rasterize_glyph_rows_at(font_file, size, text, 16)
        widths = [len(g[0]) for g in glyphs]
        expected_total = sum(widths) + max(0, len(widths) - 1)
        self.assertEqual(mask.width, expected_total)
        x = 0
        for i, gw in enumerate(widths):
            x += gw
            if i < len(widths) - 1:
                gap_col = [mask.getpixel((x, y)) for y in range(16)]
                self.assertEqual(max(gap_col), 0, f"no blank gap after glyph {i} in {text!r}@{size}")
                x += 1

    def test_strip_masks_keep_blank_column_between_every_glyph(self):
        samples = ["17:23:48", "01:00:00", "СООБЩЕНИЕ", "USD 92.45 ▲", "ОФФЛАЙН", "↑ 07:00"]
        for text in samples:
            with self.subTest(text=text):
                self._assert_gaps(
                    kfonts.render_strip_mask(text, size=16, font_key="pixel", panel_h=16),
                    16, text,
                )
                for size in (14, 12, 10, 8):
                    with self.subTest(text=text, size=size):
                        self._assert_gaps(
                            kfonts.render_compact_strip_mask(
                                text, size=size, font_key="pixel", panel_h=16, gap=1,
                            ),
                            size, text,
                        )


class AstroCompactStaticTest(unittest.TestCase):
    def _moon(self, frac: float, lang: str) -> dict:
        ref = datetime(2000, 1, 6, 18, 14, 0, tzinfo=timezone.utc)
        synodic = 29.530588853
        return astro.compute_moon(ref + timedelta(days=frac * synodic), lang)

    def test_moon_full_names_and_compact_panel_labels(self):
        banned = ("РАСТ.", "УБЫВ.", "ПОЛН.", "QTR")
        expected_short_ru = {
            0.02: "Новая", 0.10: "Молодая", 0.25: "Первая", 0.40: "Растущая",
            0.50: "Полная", 0.60: "Убывает", 0.75: "Третья", 0.90: "Старая",
        }
        expected_short_en = {
            0.02: "New Moon", 0.10: "Crescent", 0.25: "First", 0.40: "Gibbous",
            0.50: "Full", 0.60: "Waning", 0.75: "Last", 0.90: "Old Moon",
        }
        for lang, exp in (("ru", expected_short_ru), ("en", expected_short_en)):
            for frac, short in exp.items():
                with self.subTest(lang=lang, frac=frac):
                    m = self._moon(frac, lang)
                    label = m["short"]
                    self.assertEqual(label, short)
                    self.assertTrue(m["name"])
                    self.assertNotIn(".", label)
                    self.assertNotIn(".", m["name"])
                    for token in banned:
                        self.assertNotIn(token, m["name"].upper())
                        self.assertNotIn(token, label.upper())
                    self.assertLessEqual(astro._tiny_text_width(label), 47)
        self.assertEqual(self._moon(0.02, "ru")["name"], "4-я четверть")
        self.assertEqual(self._moon(0.25, "ru")["name"], "1-я четверть")
        self.assertEqual(self._moon(0.50, "ru")["name"], "2-я четверть")
        self.assertEqual(self._moon(0.75, "ru")["name"], "3-я четверть")
        self.assertEqual(self._moon(0.10, "ru")["name"], "Молодая Луна")
        self.assertEqual(self._moon(0.40, "ru")["name"], "Растущая Луна")
        self.assertEqual(self._moon(0.60, "ru")["name"], "Убывающая Луна")
        self.assertEqual(self._moon(0.90, "ru")["name"], "Старая Луна")

    def test_all_russian_label_glyphs_exist_in_5x6_font(self):
        labels = ["Новая", "Молодая", "Первая", "Растущая", "Полная", "Убывает",
                  "Третья", "Старая", "5ч58м", "58м", "+3м", "−2м", "0м", "+45с",
                  "24ч00м", "00ч00м", "5h58m", "58m", "+3m", "-2m", "0m", "+45s",
                  "24h00m", "00h00m", "ПОЛЯРНЫЙ", "ПОЛЯРНАЯ", "ДЕНЬ", "НОЧЬ",
                  "Отличный", "Умеренно", "Средний", "Плохой", "Спокойно", "Волнение",
                  "Буря G1", "Буря G2", "Буря G3", "Буря G4+", "Низкий", "Высокий",
                  "Опасный", "Нет", "Нет сети"]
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

    def test_moon_screen_is_static_and_fits_panel(self):
        quarter = self._moon(0.75, "ru")
        self.assertEqual(quarter["name"], "3-я четверть")
        self.assertEqual(quarter["short"], "Третья")
        self.assertLessEqual(astro._tiny_text_width(quarter["short"]), 47)
        for frac, lang in ((0.40, "ru"), (0.10, "en"), (0.75, "ru"), (0.90, "en")):
            m = self._moon(frac, lang)
            summary = {"lang": lang, "moon": m}
            frames = [astro._screen_moon(summary, step) for step in range(48)]
            text_crops = {fr.crop((astro.TINY_TEXT_X, 0, 64, 16)).tobytes() for fr in frames}
            self.assertEqual(len(text_crops), 1, "Moon text must stay static (no scroll)")
            # Both text rows fit strictly inside the 16..62 text window.
            self.assertLessEqual(astro._tiny_text_width(f"{m['illum']}%"), 47)
            self.assertLessEqual(astro._tiny_text_width(m["short"]), 47)

    def test_compact_day_and_delta_labels_fit_without_scrolling(self):
        self.assertEqual(astro.format_day_compact(5 * 3600 + 58 * 60, "ru"), "5ч58м")
        self.assertEqual(astro.format_day_compact(5 * 3600 + 58 * 60, "en"), "5h58m")
        self.assertEqual(astro.format_day_compact(58 * 60 + 30, "ru"), "58м")
        self.assertEqual(astro.format_day_compact(58 * 60 + 30, "en"), "58m")
        self.assertEqual(astro.format_day_compact(0, "ru", "polar_night"), "00ч00м")
        self.assertEqual(astro.format_day_compact(86400, "ru", "polar_day"), "24ч00м")
        self.assertEqual(astro.format_day_compact(0, "en", "polar_night"), "00h00m")
        self.assertEqual(astro.format_day_compact(86400, "en", "polar_day"), "24h00m")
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
                self.assertLessEqual(astro._tiny_text_width(label), 47)
        for t in ("5ч58м", "5h58m", "24ч00м", "24h00m", "58м", "58m"):
            self.assertLessEqual(astro._tiny_text_width(t), 35)

    def test_summary_day_and_delta_match_compact_panel_labels(self):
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
                    self.assertLessEqual(astro._tiny_text_width(s["panel_day"]), 47)
                    self.assertLessEqual(astro._tiny_text_width(s["panel_delta"]), 47)
        moscow = astro.get_summary(cases[0][0], cases[0][1], cases[0][2], "ru")
        self.assertRegex(moscow["panel_day"], r"^\d+ч\d{2}м$")
        self.assertNotIn(" ", moscow["panel_day"])

    def test_sun_times_and_daylight_screens_are_static(self):
        src = (ROOT / "app" / "astro.py").read_text(encoding="utf-8")
        self.assertNotIn("ПОЛЯР.", src)
        self.assertLessEqual(astro._tiny_text_width("ПОЛЯРНЫЙ"), 47)
        self.assertLessEqual(astro._tiny_text_width("ПОЛЯРНАЯ"), 47)
        polar_summary = {
            "lang": "ru", "sunrise": "—", "sunset": "—", "polar": "polar_day",
            "panel_day": "24ч00м", "panel_delta": "0м", "delta_s": 0,
        }
        polar_frames = [astro._screen_sun_times(polar_summary, step) for step in range(16)]
        polar_text = {fr.crop((astro.TINY_TEXT_X, 0, 64, 16)).tobytes() for fr in polar_frames}
        self.assertEqual(len(polar_text), 1)
        summary = {
            "lang": "ru", "sunrise": "—", "sunset": "—", "polar": None,
            "panel_day": "5ч58м", "panel_delta": "+3м", "delta_s": 180,
        }
        frames = [astro._screen_daylight(summary, step) for step in range(8)]
        self.assertEqual(len({fr.crop((astro.TINY_TEXT_X, 0, 64, 16)).tobytes() for fr in frames}), 1)
        self.assertGreater(len({fr.crop((0, 0, 16, 16)).tobytes() for fr in frames}), 1)
        for polar, day, delta in (("polar_day", "24ч00м", "0м"), ("polar_night", "00ч00м", "0м")):
            ps = {"lang": "ru", "sunrise": "—", "sunset": "—", "polar": polar,
                  "panel_day": day, "panel_delta": delta, "delta_s": 0}
            pframes = [astro._screen_daylight(ps, step) for step in range(8)]
            self.assertEqual(len({fr.crop((astro.TINY_TEXT_X, 0, 64, 16)).tobytes() for fr in pframes}), 1)
        sun_times = [astro._screen_sun_times({**summary, "sunrise": "05:58", "sunset": "20:41"}, step)
                     for step in range(8)]
        self.assertEqual(len({fr.crop((astro.TINY_TEXT_X, 0, 64, 16)).tobytes() for fr in sun_times}), 1)

    def test_i18n_and_hint_use_compact_astro_units(self):
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('"5ч58м / +3м": "5h58m / +3m"', i18n)
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<code>5ч58м / +3м</code>", html)
        self.assertNotIn("07ч01м", html)


class EcoCompactStaticTest(unittest.TestCase):
    def test_eco_hazard_full_names_and_compact_panel_labels(self):
        self.assertEqual(eco.classify_uv(4.0, "ru")[0], "Умеренный")
        self.assertEqual(eco.classify_uv(4.0, "ru")[1], "Умеренно")
        self.assertEqual(eco.classify_uv(8.5, "ru")[1], "Опасный")
        self.assertEqual(eco.classify_kp(4.5, "ru")[0], "Возмущённо")
        self.assertEqual(eco.classify_kp(4.5, "ru")[1], "Волнение")
        self.assertEqual(eco.classify_kp(5.5, "ru")[0], "Магнитная буря G1")
        self.assertEqual(eco.classify_kp(5.5, "ru")[1], "Буря G1")
        self.assertEqual(eco.classify_aqi(30, "ru")[1], "Хороший")
        for fn, val in ((eco.classify_aqi, 30), (eco.classify_uv, 4.0), (eco.classify_kp, 4.5)):
            for lang in ("ru", "en"):
                label = fn(val, lang)[1]
                self.assertNotIn(".", label)
                self.assertLessEqual(eco._text_width_5x6(label), 47)
        for fn, values in (
            (eco.classify_aqi, (None, 10, 30, 60, 90, 150, 300)),
            (eco.classify_uv, (None, 1.0, 4.0, 7.0, 9.0)),
            (eco.classify_kp, (None, 2.0, 4.5, 5.5, 6.5, 7.5, 9.0)),
        ):
            for lang in ("ru", "en"):
                for val in values:
                    with self.subTest(fn=fn.__name__, lang=lang, val=val):
                        full, compact, _ = fn(val, lang)
                        self.assertTrue(full)
                        self.assertTrue(compact)
                        self.assertNotIn(".", compact)
                        self.assertLessEqual(eco._text_width_5x6(compact), 47)

    def test_eco_screens_are_static_and_fit(self):
        cases = (
            (eco._screen_aqi, {"lang": "ru", "eaqi": 60, "pm2_5": 12.3}),
            (eco._screen_aqi, {"lang": "en", "eaqi": None, "pm2_5": None}),
            (eco._screen_uv, {"lang": "ru", "uv": 4.0}),
            (eco._screen_uv, {"lang": "en", "uv": None}),
            (eco._screen_kp, {"lang": "ru", "kp": 5.5}),
            (eco._screen_kp, {"lang": "en", "kp": 9.0}),
        )
        for screen, summary in cases:
            with self.subTest(screen=screen.__name__, lang=summary["lang"]):
                frames = [screen(summary, step) for step in range(8)]
                text_crops = {fr.crop((eco.ECO_TEXT_X, 0, 64, 16)).tobytes() for fr in frames}
                self.assertEqual(len(text_crops), 1, "Eco text must stay static (no scroll)")
        self.assertEqual(eco._text_width_5x6("Умеренно"), 43)
        self.assertLessEqual(eco._text_width_5x6("Буря G4+"), 47)


if __name__ == "__main__":
    unittest.main()

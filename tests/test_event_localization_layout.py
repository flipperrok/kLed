"""Regression tests for Events language paths and icon/text centring geometry."""
from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

from app import extras, main

ROOT = Path(__file__).resolve().parent.parent
CFG = {"font": "pixel", "color": "ffb020", "duration": 8}
BASE_NOW = datetime(2026, 12, 31, 0, 0)  # Christmas (Jan 7, 00:00) is exactly 7 days away
XMAS = {
    "id": "xmas",
    "name": "Рождество",
    "date": "2027-01-07",
    "time": "00:00",
    "icon": "gift",
    "color": "ffb020",
    "yearly": True,
}


def _gif_frames(raw: bytes) -> list[Image.Image]:
    im = Image.open(io.BytesIO(raw))
    frames = []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        frames.append(im.convert("RGB").copy())
    return frames


def _ink_pixels(img: Image.Image, x0: int = 0, x1: int = 64, y0: int = 0, y1: int = 16):
    px = img.load()
    return [
        (x, y)
        for y in range(y0, y1)
        for x in range(x0, x1)
        if px[x, y] != (0, 0, 0)
    ]


def _bbox(img: Image.Image, x0: int = 0, x1: int = 64, y0: int = 0, y1: int = 16):
    pts = _ink_pixels(img, x0, x1, y0, y1)
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


class EventLanguageRegressionTest(unittest.TestCase):
    def test_normalize_lang_accepts_locale_forms(self):
        for raw in ("ru", "RU", " ru ", "ru-RU", "ru_RU"):
            self.assertEqual(extras.normalize_lang(raw), "ru", raw)
            self.assertEqual(extras.plural_days(7, raw), "7 дней", raw)
            self.assertEqual(extras._event_term_text(7, False, raw), "7 дней", raw)
        for raw in ("en", "EN", "en-US", "", None, "de"):
            self.assertEqual(extras.normalize_lang(raw), "en", raw)
            self.assertEqual(extras.plural_days(7, raw), "7 days", raw)

    def test_christmas_7_days_frame_is_russian_in_ru_and_english_in_en(self):
        ru = extras._event_days_frame(XMAS, CFG, 7, False, "ru")
        en = extras._event_days_frame(XMAS, CFG, 7, False, "en")
        ru_locale = extras._event_days_frame(XMAS, CFG, 7, False, "ru-RU")
        self.assertNotEqual(ru.tobytes(), en.tobytes())
        self.assertEqual(ru.tobytes(), ru_locale.tobytes())
        ru_mask = extras.event_text_mask(CFG, "7 дней")
        en_mask = extras.event_text_mask(CFG, "7 days")
        expected_ru = extras._event_days_compose(
            XMAS, CFG, ru_mask, extras.event_term_x(ru_mask.width)
        )
        expected_en = extras._event_days_compose(
            XMAS, CFG, en_mask, extras.event_term_x(en_mask.width)
        )
        self.assertEqual(ru.tobytes(), expected_ru.tobytes())
        self.assertEqual(en.tobytes(), expected_en.tobytes())
        self.assertNotEqual(ru.tobytes(), expected_en.tobytes())
        for days, term in ((1, "1 день"), (2, "2 дня"), (5, "5 дней"), (7, "7 дней")):
            with self.subTest(days=days):
                frame = extras._event_days_frame(XMAS, CFG, days, False, "ru")
                mask = extras.event_text_mask(CFG, term)
                expected = extras._event_days_compose(
                    XMAS, CFG, mask, extras.event_term_x(mask.width)
                )
                self.assertEqual(frame.tobytes(), expected.tobytes())

    def test_christmas_days_screen_media_and_preview_follow_language(self):
        ru_days = extras.build_event_days_screen_media(XMAS, CFG, 7, False, "ru", hold_tail=False)
        en_days = extras.build_event_days_screen_media(XMAS, CFG, 7, False, "en", hold_tail=False)
        ru_frames = _gif_frames(ru_days["gif"])
        en_frames = _gif_frames(en_days["gif"])
        self.assertEqual(ru_frames[-1].tobytes(), extras._event_days_frame(XMAS, CFG, 7, False, "ru").tobytes())
        self.assertEqual(en_frames[-1].tobytes(), extras._event_days_frame(XMAS, CFG, 7, False, "en").tobytes())
        self.assertNotEqual(ru_frames[-1].tobytes(), en_frames[-1].tobytes())

        ru_media = extras.build_event_media(XMAS, CFG, BASE_NOW, False, "ru")
        en_media = extras.build_event_media(XMAS, CFG, BASE_NOW, False, "en")
        self.assertEqual(ru_media["days"], 7)
        self.assertEqual(ru_media["label"], "событие «Рождество» · 7 дней")
        self.assertEqual(en_media["label"], "event “Рождество” · 7 days")
        self.assertEqual(_gif_frames(ru_media["gif"])[-1].tobytes(), ru_frames[-1].tobytes())
        self.assertEqual(_gif_frames(en_media["gif"])[-1].tobytes(), en_frames[-1].tobytes())

    def test_events_preview_api_ru_en_and_locale_variant(self):
        old_data_dir, old_events_file = extras.DATA_DIR, extras.EVENTS_FILE
        with tempfile.TemporaryDirectory() as tmp:
            extras.DATA_DIR = Path(tmp)
            extras.EVENTS_FILE = Path(tmp) / "events.json"
            try:
                extras.save_events({"active": False, "font": "pixel", "color": "ffb020",
                                    "duration": 8, "items": [dict(XMAS)]})
                with mock.patch.object(main, "_now_local", lambda: BASE_NOW):
                    transport = httpx.ASGITransport(app=main.app)
                    async def fetch():
                        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                            ru = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                            ru_locale = await client.get("/api/events/preview", params={"index": 0, "lang": "ru-RU"})
                            en = await client.get("/api/events/preview", params={"index": 0, "lang": "en"})
                            events = await client.get("/api/events")
                            return ru, ru_locale, en, events
                    ru, ru_locale, en, events = asyncio.run(fetch())
                self.assertEqual(ru.status_code, 200)
                self.assertEqual(ru.headers["content-type"], "image/gif")
                ru_last = _gif_frames(ru.content)[-1]
                ru_locale_last = _gif_frames(ru_locale.content)[-1]
                en_last = _gif_frames(en.content)[-1]
                self.assertEqual(ru_last.tobytes(),
                                 extras._event_days_frame(XMAS, CFG, 7, False, "ru").tobytes())
                self.assertEqual(ru_locale_last.tobytes(), ru_last.tobytes())
                self.assertEqual(en_last.tobytes(),
                                 extras._event_days_frame(XMAS, CFG, 7, False, "en").tobytes())
                self.assertNotEqual(ru_last.tobytes(), en_last.tobytes())
                body = events.json()
                self.assertEqual(body["state"]["items"][0]["days"], 7)
                self.assertEqual(body["state"]["items"][0]["name"], "Рождество")
            finally:
                extras.DATA_DIR, extras.EVENTS_FILE = old_data_dir, old_events_file

    def test_web_events_language_paths_are_present(self):
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        i18n = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("if (uiLang() === 'ru')", js)
        self.assertIn("return num + (a === 1 ? ' day' : ' days');", js)
        self.assertIn("/api/events/preview?index=0&lang=' + encodeURIComponent(uiLang())", js)
        self.assertIn('["^(\\\\d+)\\\\s+дня$", "$1 days"]', i18n)
        self.assertIn('["^(\\\\d+)\\\\s+дней$", "$1 days"]', i18n)
        self.assertIn('["^1\\\\s+день$", "1 day"]', i18n)


class EventPrefetchLanguageTest(unittest.IsolatedAsyncioTestCase):
    async def test_prefetch_cache_serves_current_language_and_invalidates_on_switch(self):
        st = {"font": "pixel", "color": "ffb020", "duration": 8, "sub_stage": "title", "items": [dict(XMAS)]}
        spec_ru = main._event_media_spec(st, [dict(XMAS)], 0, BASE_NOW, "ru")
        spec_ru_locale = main._event_media_spec(st, [dict(XMAS)], 0, BASE_NOW, "ru-RU")
        spec_en = main._event_media_spec(st, [dict(XMAS)], 0, BASE_NOW, "en")
        key_ru = main._event_spec_cache_key(spec_ru)
        key_ru_locale = main._event_spec_cache_key(spec_ru_locale)
        key_en = main._event_spec_cache_key(spec_en)
        self.assertEqual(key_ru, key_ru_locale)
        self.assertNotEqual(key_ru, key_en)
        self.assertEqual(spec_ru["lang"], "ru")
        self.assertEqual(spec_en["lang"], "en")

        main._reset_event_prefetch_cache()
        try:
            await main._kick_event_prefetch(st, [dict(XMAS)], 0, BASE_NOW, "ru")
            task = main._event_prefetch_task
            self.assertIsNotNone(task)
            await task
            self.assertIn(key_ru, main._event_media_cache)
            ru_media = main._event_media_cache[key_ru]

            # Language switch: the prefetched English screen must be a fresh build,
            # never the cached Russian media (and vice versa).
            await main._kick_event_prefetch(st, [dict(XMAS)], 0, BASE_NOW, "en")
            task = main._event_prefetch_task
            self.assertIsNotNone(task)
            await task
            self.assertIn(key_en, main._event_media_cache)
            en_media = main._event_media_cache[key_en]
            self.assertIsNot(ru_media, en_media)
            ru_last = _gif_frames(ru_media["data"])[-1]
            en_last = _gif_frames(en_media["data"])[-1]
            self.assertEqual(ru_last.tobytes(),
                             extras._event_days_frame(XMAS, CFG, 7, False, "ru").tobytes())
            self.assertEqual(en_last.tobytes(),
                             extras._event_days_frame(XMAS, CFG, 7, False, "en").tobytes())
            self.assertNotEqual(ru_last.tobytes(), en_last.tobytes())

            # Simulate stale in-flight result completing after cache invalidation.
            main._event_media_cache.clear()
            main._event_media_cache["sentinel"] = {"kind": "old"}
            epoch = main._event_cache_epoch
            main._reset_event_prefetch_cache()
            self.assertEqual(main._event_media_cache, {})
            self.assertGreater(main._event_cache_epoch, epoch)
            await main._event_prefetch_worker("stale", spec_ru, epoch)
            self.assertNotIn("stale", main._event_media_cache)
        finally:
            main._reset_event_prefetch_cache()

    async def test_api_lang_change_invalidates_events_prefetch_cache(self):
        main._reset_event_prefetch_cache()
        main._event_media_cache["old-lang"] = {"kind": "days_gif"}
        async def _noop_gateway(_lang):
            return True
        try:
            with mock.patch.object(main, "_load_settings", lambda: {"lang": "ru"}), \
                    mock.patch.object(main, "_save_settings", lambda _st: None), \
                    mock.patch.object(main, "_sync_lang_to_gateway", _noop_gateway):
                res = await main.set_lang(main.LangReq(lang="en-US"))
                self.assertEqual(res, {"ok": True, "lang": "en"})
                self.assertEqual(main._event_media_cache, {})
                self.assertEqual(main._event_prefetch_key, "")
            await asyncio.sleep(0)
        finally:
            main._reset_event_prefetch_cache()


class EventCenteringLayoutTest(unittest.TestCase):
    def test_all_event_icons_keep_one_pixel_panel_border(self):
        for icon in extras.EVENT_ICONS:
            with self.subTest(icon=icon):
                ev = dict(XMAS, icon=icon)
                frame = extras._event_days_compose(
                    ev, CFG, Image.new("L", (0, extras.H), 0), extras.EVENT_TERM_X0
                )
                bb = _bbox(frame, 0, 14)
                self.assertIsNotNone(bb)
                min_x, min_y, max_x, max_y = bb
                self.assertGreaterEqual(min_x, 1)
                self.assertGreaterEqual(min_y, 1)
                self.assertGreaterEqual(extras.W - 1 - max_x, 0)
                self.assertLessEqual(max_x, 13)
                self.assertLessEqual(max_y, 14)

    def test_day_terms_are_centered_between_icon_cell_and_right_edge(self):
        cases = [
            ("ru", 1, "1 день"),
            ("ru", 2, "2 дня"),
            ("ru", 5, "5 дней"),
            ("ru", 7, "7 дней"),
            ("en", 1, "1 day"),
            ("en", 2, "2 days"),
            ("en", 7, "7 days"),
        ]
        for icon in ("gift", "star", "tree"):
            ev = dict(XMAS, icon=icon)
            for lang, days, term in cases:
                with self.subTest(icon=icon, lang=lang, days=days):
                    mask = extras.event_text_mask(CFG, term)
                    self.assertLessEqual(mask.width, extras.EVENT_TERM_W)
                    frame = extras._event_days_frame(ev, CFG, days, False, lang)
                    tb = _bbox(frame, 14, extras.W)
                    self.assertIsNotNone(tb)
                    min_x, _min_y, max_x, _max_y = tb
                    # Icon cell occupies x=0..13; gap starts at x=14.
                    gap_left = min_x - 14
                    gap_right = extras.W - 1 - max_x
                    self.assertGreaterEqual(gap_left, 1, "text must not stick to the icon")
                    self.assertGreaterEqual(gap_right, 1, "text must not stick to the right edge")
                    self.assertLessEqual(abs(gap_left - gap_right), 1,
                                         f"asymmetric margins: left={gap_left}, right={gap_right}")
                    self.assertEqual(max_x - min_x + 1, mask.width)
                    if lang == "ru" and days == 7:
                        self.assertEqual((min_x, max_x), (15, 62))
                        self.assertEqual((gap_left, gap_right), (1, 1))

    def test_days_text_vertical_center_matches_gift_icon(self):
        frame = extras._event_days_frame(XMAS, CFG, 7, False, "ru")
        icon_bb = _bbox(frame, 0, 14)
        text_bb = _bbox(frame, 14, extras.W)
        self.assertIsNotNone(icon_bb)
        self.assertIsNotNone(text_bb)
        icon_cy = (icon_bb[1] + icon_bb[3]) / 2.0
        text_cy = (text_bb[1] + text_bb[3]) / 2.0
        self.assertAlmostEqual(icon_cy, text_cy, places=6)
        self.assertGreaterEqual(text_bb[1], 1)
        self.assertLessEqual(text_bb[3], extras.H - 2)

    def test_countdown_text_is_centered_horizontally_and_vertically(self):
        for rem in (0, 1, 3599, 3600, 17 * 3600 + 23 * 60 + 48, 86399):
            with self.subTest(rem=rem):
                frame = extras.render_event_countdown_frame(XMAS, CFG, rem)
                icon_bb = _bbox(frame, 0, 14)
                text_bb = _bbox(frame, 14, extras.W)
                self.assertIsNotNone(icon_bb)
                self.assertIsNotNone(text_bb)
                min_x, min_y, max_x, max_y = text_bb
                gap_left = min_x - 14
                gap_right = extras.W - 1 - max_x
                self.assertGreaterEqual(gap_left, 1)
                self.assertGreaterEqual(gap_right, 1)
                self.assertLessEqual(abs(gap_left - gap_right), 1)
                self.assertAlmostEqual((icon_bb[1] + icon_bb[3]) / 2.0,
                                       (min_y + max_y) / 2.0, places=6)
                self.assertGreaterEqual(min_y, 1)
                self.assertLessEqual(max_y, extras.H - 2)

    def test_title_frame_centering_and_vertical_margins(self):
        short = dict(XMAS, name="Отпуск", icon="case")
        frame = extras.render_event_title_frame(short, CFG)
        bb = _bbox(frame)
        self.assertIsNotNone(bb)
        min_x, min_y, max_x, max_y = bb
        left = min_x
        right = extras.W - 1 - max_x
        self.assertGreaterEqual(left, 1)
        self.assertGreaterEqual(right, 1)
        self.assertLessEqual(abs(left - right), 1)
        self.assertGreaterEqual(min_y, 1)
        self.assertLessEqual(max_y, extras.H - 2)
        self.assertGreaterEqual((min_y + max_y) / 2.0, 7.5)

        # Long scrolling titles also keep the same optical vertical centring.
        long = dict(XMAS, name="Рождество")
        frames, _delays, _dur = extras._event_title_timed_frames(long, CFG)
        lit = [fr for fr in frames if _bbox(fr) is not None]
        self.assertTrue(lit)
        mid_bb = _bbox(lit[len(lit) // 2])
        self.assertIsNotNone(mid_bb)
        self.assertGreaterEqual(mid_bb[1], 1)
        self.assertLessEqual(mid_bb[3], extras.H - 2)
        self.assertGreaterEqual((mid_bb[1] + mid_bb[3]) / 2.0, 7.5)


if __name__ == "__main__":
    unittest.main()

"""Tests for per-event enable/disable (`enabled`) and 1-hour `yearly` date rollover."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time as real_time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_event_transitions import (  # noqa: E402
    CFG, W, H, _FakeBridge, _FakeTime, _Scenario, _gif_frames, _same,
)
from test_playlist_and_scroll_boundaries import _PlaylistEnv  # noqa: E402
from app import extras, main  # noqa: E402


class _IsolatedDataDir:
    """Context manager redirecting app/extras state files into a temporary directory."""

    def __init__(self, tmp: str):
        self.tmp = Path(tmp)

    def __enter__(self):
        from app import astro, eco, ha_mqtt, weather
        self._saved = (
            extras.DATA_DIR, extras.EVENTS_FILE, extras.REMINDERS_FILE,
            extras.FINANCE_FILE, extras.ALARMS_FILE, extras.SLEEP_FILE,
            extras.PLAYLIST_FILE, extras.PIXEL_GALLERY_FILE,
            main.DATA_DIR, main.SETTINGS_FILE, main.CLOCK_FILE,
            main.TIMER_FILE, main.PANEL_STATE_FILE, main.SCENE_FILE,
            main.PRESET_CONFIG_FILE, main.PRESET_STATE_FILE,
            weather.DATA_DIR, weather.STATE_FILE,
            astro.DATA_DIR, astro.STATE_FILE,
            eco.DATA_DIR, eco.STATE_FILE,
            ha_mqtt.DATA_DIR, ha_mqtt.SENSORS_FILE, ha_mqtt.MQTT_FILE,
        )
        t = self.tmp
        extras.DATA_DIR = t
        extras.EVENTS_FILE = t / "events.json"
        extras.REMINDERS_FILE = t / "reminders.json"
        extras.FINANCE_FILE = t / "finance.json"
        extras.ALARMS_FILE = t / "alarms.json"
        extras.SLEEP_FILE = t / "sleep.json"
        extras.PLAYLIST_FILE = t / "playlist.json"
        extras.PIXEL_GALLERY_FILE = t / "pixel_gallery.json"
        main.DATA_DIR = t
        main.SETTINGS_FILE = t / "settings.json"
        main.CLOCK_FILE = t / "clock.json"
        main.TIMER_FILE = t / "timer.json"
        main.PANEL_STATE_FILE = t / "panel_state.json"
        main.SCENE_FILE = t / "scene.json"
        main.PRESET_CONFIG_FILE = t / "presets.json"
        main.PRESET_STATE_FILE = t / "preset_state.json"
        weather.DATA_DIR = t
        weather.STATE_FILE = t / "weather.json"
        astro.DATA_DIR = t
        astro.STATE_FILE = t / "astro.json"
        eco.DATA_DIR = t
        eco.STATE_FILE = t / "eco.json"
        ha_mqtt.DATA_DIR = t
        ha_mqtt.SENSORS_FILE = t / "sensors.json"
        ha_mqtt.MQTT_FILE = t / "mqtt.json"
        main._reset_event_prefetch_cache()
        return t

    def __exit__(self, *exc):
        from app import astro, eco, ha_mqtt, weather
        main._reset_event_prefetch_cache()
        main._playlist_off()
        (
            extras.DATA_DIR, extras.EVENTS_FILE, extras.REMINDERS_FILE,
            extras.FINANCE_FILE, extras.ALARMS_FILE, extras.SLEEP_FILE,
            extras.PLAYLIST_FILE, extras.PIXEL_GALLERY_FILE,
            main.DATA_DIR, main.SETTINGS_FILE, main.CLOCK_FILE,
            main.TIMER_FILE, main.PANEL_STATE_FILE, main.SCENE_FILE,
            main.PRESET_CONFIG_FILE, main.PRESET_STATE_FILE,
            weather.DATA_DIR, weather.STATE_FILE,
            astro.DATA_DIR, astro.STATE_FILE,
            eco.DATA_DIR, eco.STATE_FILE,
            ha_mqtt.DATA_DIR, ha_mqtt.SENSORS_FILE, ha_mqtt.MQTT_FILE,
        ) = self._saved


class EventEnabledStateAndApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_migration_put_get_and_backup_roundtrip_preserve_disabled_events(self):
        base_now = datetime(2027, 1, 1, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp) as t:
            # 1) Legacy events.json without "enabled" field migrates every event to enabled=True.
            legacy = {
                "active": False,
                "font": "pixel",
                "color": "ffb020",
                "duration": 8,
                "items": [
                    {"id": "e1", "name": "Рождество", "date": "2027-01-07", "time": "00:00", "icon": "star", "yearly": True},
                    {"id": "e2", "name": "Отпуск", "date": "2027-06-15", "time": "09:00", "icon": "case", "yearly": False},
                ],
            }
            (t / "events.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
            loaded = extras.load_events()
            self.assertEqual([it["enabled"] for it in loaded["items"]], [True, True])

            clock = _FakeTime()
            fake_bridge = _FakeBridge(clock)
            with mock.patch.object(main, "_now_local", lambda: base_now), \
                    mock.patch.object(main, "_ui_lang", lambda *a: "ru"), \
                    mock.patch.object(main, "bridge", fake_bridge):
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    r0 = await client.get("/api/events")
                    self.assertEqual(r0.status_code, 200)
                    items0 = r0.json()["state"]["items"]
                    self.assertEqual([(x["id"], x["enabled"]) for x in items0], [("e1", True), ("e2", True)])

                    # 2) Toggle first event off via PUT /api/events: stays in events.json in place.
                    put_items = [
                        {**items0[0], "enabled": False},
                        {**items0[1], "enabled": True},
                    ]
                    rp = await client.put("/api/events", json={
                        "font": "pixel", "color": "ffb020", "duration": 10,
                        "countdown_lead_min": 15, "items": put_items,
                    })
                    self.assertEqual(rp.status_code, 200)
                    st_disk = json.loads((t / "events.json").read_text(encoding="utf-8"))
                    self.assertEqual([(x["id"], x["enabled"]) for x in st_disk["items"]], [("e1", False), ("e2", True)])
                    self.assertEqual(
                        [(x["id"], x["enabled"]) for x in rp.json()["state"]["items"]],
                        [("e1", False), ("e2", True)],
                    )

                    # 3) /api/events/preview?index=0 renders the FIRST ENABLED event ("Отпуск"), not disabled "Рождество"!
                    prev_resp = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                    self.assertEqual(prev_resp.status_code, 200)
                    prev_frames, _ = _gif_frames(prev_resp.content)
                    expected_vacation_title = extras.render_event_title_frame(loaded["items"][1], {"font": "pixel", "color": "ffb020", "duration": 10})
                    self.assertTrue(_same(prev_frames[0], expected_vacation_title))
                    # Arbitrary index wraps cleanly without HTTP 500.
                    prev_wrap = await client.get("/api/events/preview", params={"index": 7, "lang": "ru"})
                    self.assertEqual(prev_wrap.status_code, 200)

                    # 4) Export backup -> wipe -> import backup -> both enabled & disabled events restored intact.
                    bk = await client.get("/api/backup")
                    self.assertEqual(bk.status_code, 200)
                    bundle = json.loads(bk.content.decode("utf-8"))
                    self.assertEqual(
                        [(x["id"], x["enabled"]) for x in bundle["data"]["events"]["items"]],
                        [("e1", False), ("e2", True)],
                    )
                    self.assertEqual(bundle["data"]["events"]["countdown_lead_min"], 15)

                    (t / "events.json").write_text("{}", encoding="utf-8")
                    imp = await client.post(
                        "/api/backup",
                        files={"file": ("backup.json", bk.content, "application/json")},
                    )
                    self.assertEqual(imp.status_code, 200)
                    restored = extras.load_events()
                    self.assertEqual(
                        [(x["id"], x["enabled"]) for x in restored["items"]],
                        [("e1", False), ("e2", True)],
                    )
                    self.assertEqual(restored["countdown_lead_min"], 15)

                    # 5) Disable all events -> /api/events/preview returns 404 (no 500), /api/events/show returns 400.
                    await client.put("/api/events", json={
                        "items": [{**x, "enabled": False} for x in put_items],
                    })
                    p404 = await client.get("/api/events/preview", params={"index": 0, "lang": "ru"})
                    self.assertEqual(p404.status_code, 404)
                    sh_ru = await client.post("/api/events/show")
                    self.assertEqual(sh_ru.status_code, 400)
                    self.assertIn("включ", sh_ru.json()["detail"].lower())

                with mock.patch.object(main, "_ui_lang", lambda *a: "en"):
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client_en:
                        sh_en = await client_en.post("/api/events/show")
                        self.assertEqual(sh_en.status_code, 400)
                        self.assertIn("enable", sh_en.json()["detail"].lower())

    async def test_live_toggle_switches_active_event_immediately_and_all_off_stops_cleanly(self):
        base_now = datetime(2027, 1, 1, 12, 0, 0)
        ev1 = {"id": "e1", "name": "Первое", "date": "2027-01-05", "time": "00:00", "icon": "gift", "color": "ff4040", "yearly": False, "enabled": True}
        ev2 = {"id": "e2", "name": "Второе", "date": "2027-01-10", "time": "00:00", "icon": "star", "color": "30d0ff", "yearly": False, "enabled": True}
        ev3 = {"id": "e3", "name": "Третье", "date": "2027-01-20", "time": "00:00", "icon": "case", "color": "00ff88", "yearly": False, "enabled": True}

        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp):
            async with _Scenario(tmp, [ev1, ev2, ev3], base_now, duration=8) as sc:
                main._save_panel_state({"kind": "events"})
                await main._push_events(force=True)
                await sc.settle()
                self.assertEqual(extras.load_events()["event_id"], "e1")

                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    live1 = (await client.get("/api/panel/live")).json()
                    self.assertEqual(live1["kind"], "events")
                    self.assertIn("e1", live1["key"])

                    # Disable currently displayed e1 -> prefetch cache resets and panel immediately switches to e2!
                    r_sw = await client.put("/api/events", json={
                        "font": "pixel", "color": "ffb020", "duration": 8, "countdown_lead_min": 10,
                        "items": [{**ev1, "enabled": False}, ev2, ev3],
                    })
                    self.assertEqual(r_sw.status_code, 200)
                    self.assertTrue(r_sw.json()["pushed"])
                    st_after = extras.load_events()
                    self.assertTrue(st_after["active"])
                    self.assertEqual(st_after["event_id"], "e2")
                    self.assertEqual(st_after["idx"], 0)
                    self.assertEqual(len([x for x in st_after["items"] if not x["enabled"]]), 1)

                    live2 = (await client.get("/api/panel/live")).json()
                    self.assertEqual(live2["kind"], "events")
                    self.assertIn("e2", live2["key"])

                    # Disable remaining e2 and e3 while active -> stops Events, clears panel to black!
                    displays_before = len(sc.bridge.displays)
                    r_off = await client.put("/api/events", json={
                        "font": "pixel", "color": "ffb020", "duration": 8, "countdown_lead_min": 10,
                        "items": [
                            {**ev1, "enabled": False},
                            {**ev2, "enabled": False},
                            {**ev3, "enabled": False},
                        ],
                    })
                    self.assertEqual(r_off.status_code, 200)
                    self.assertFalse(r_off.json()["active"])
                    self.assertFalse(extras.load_events()["active"])
                    self.assertGreater(len(sc.bridge.displays), displays_before)
                    self.assertEqual(sc.bridge.displays[-1]["name"], "black.png")
                    black_im = Image.open(io.BytesIO(sc.bridge.displays[-1]["data"])).convert("RGB")
                    self.assertIsNone(black_im.getbbox())

                    live_off = (await client.get("/api/panel/live")).json()
                    self.assertEqual(live_off["kind"], "idle")
                    self.assertEqual(live_off["key"], "idle:black")
                    # All 3 disabled events remain stored on disk.
                    self.assertEqual([x["id"] for x in extras.load_events()["items"]], ["e1", "e2", "e3"])

    async def test_disabled_events_excluded_from_continuous_window_climax_and_playlist(self):
        # Disabled event is 2 min away (inside 10-min continuous window!); enabled event is 5 days away.
        base_now = datetime(2027, 1, 1, 12, 0, 0)
        ev_disabled_soon = {
            "id": "soon_off", "name": "Отключённое", "date": "2027-01-01", "time": "12:02",
            "icon": "gift", "color": "ff4040", "yearly": False, "enabled": False,
        }
        ev_enabled_days = {
            "id": "xmas_on", "name": "Рождество", "date": "2027-01-07", "time": "00:00",
            "icon": "star", "color": "ffd040", "yearly": True, "enabled": True,
        }
        self.assertIsNone(extras.event_continuous_choice(
            [ev_disabled_soon, ev_enabled_days], base_now, {"countdown_lead_min": 10},
        ))

        with tempfile.TemporaryDirectory() as tmp:
            async with _PlaylistEnv(tmp, base_now) as env:
                extras.save_events({
                    "active": False, "font": "pixel", "color": "ffb020",
                    "duration": 5, "countdown_lead_min": 10,
                    "items": [ev_disabled_soon, ev_enabled_days],
                })
                # Disabled event inside countdown_lead_min must NOT trigger priority window!
                prio, _ = main._events_priority_window_active(now_dt=base_now)
                self.assertFalse(prio)

                # Playlist [clock (5s), events (5s)]: starts on clock (not preempted by disabled soon_off),
                # then on events step shows ONLY xmas_on, never soon_off.
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [
                        {"type": "clock", "duration": 5},
                        {"type": "events", "duration": 5},
                    ],
                })
                await main.playlist_start()
                self.assertEqual(extras.load_playlist()["current"], 0)
                await env.drive(5.5)
                self.assertEqual(extras.load_playlist()["current"], 1)
                self.assertEqual(extras.load_events()["event_id"], "xmas_on")
                self.assertFalse(any(d["name"] == "event_cont.gif" for d in env.bridge.displays))

                # Now disable ALL events while Playlist is on the events step -> immediately skips back to clock!
                extras.save_events({
                    **extras.load_events(),
                    "items": [
                        dict(ev_disabled_soon, enabled=False),
                        dict(ev_enabled_days, enabled=False),
                    ],
                })
                await env.step(0.05)
                self.assertEqual(extras.load_playlist()["current"], 0)
                self.assertFalse(extras.load_events()["active"])
                self.assertTrue(main._load_clock()["enabled"])

                # Starting a single-step [events] playlist with 0 enabled events does not crash or hang,
                # and activates as soon as an event is re-enabled.
                extras.save_playlist({
                    "active": False, "current": 0, "step_started_at": 0,
                    "steps": [{"type": "events", "duration": 5}],
                })
                await main.playlist_start()
                await env.drive(2.0)
                self.assertFalse(extras.load_events()["active"])
                extras.save_events({
                    **extras.load_events(),
                    "items": [
                        dict(ev_disabled_soon, enabled=False),
                        dict(ev_enabled_days, enabled=True),
                    ],
                })
                await env.step(0.05)
                self.assertTrue(extras.load_events()["active"])
                self.assertEqual(extras.load_events()["event_id"], "xmas_on")

    async def test_ha_mode_set_events_with_all_disabled_preserves_running_clock(self):
        base_now = datetime(2027, 1, 1, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp):
            clock = _FakeTime()
            fake_bridge = _FakeBridge(clock)
            main._save_clock({"enabled": True, "style": "minimal", "color": "00ff88", "h24": True})
            extras.save_events({
                "active": False, "font": "pixel", "color": "ffb020", "duration": 8,
                "items": [{"id": "e1", "name": "Тест", "date": "2027-05-01", "time": "00:00", "icon": "gift", "yearly": False, "enabled": False}],
            })
            with mock.patch.object(main, "_now_local", lambda: base_now), \
                    mock.patch.object(main, "bridge", fake_bridge):
                await main._handle_mqtt_command("mode_set", "events")
                self.assertTrue(main._load_clock()["enabled"])
                self.assertFalse(extras.load_events()["active"])
                self.assertEqual(main._current_ha_mode_name(), "clock")


class YearlyRolloverAndTimezoneTest(unittest.IsolatedAsyncioTestCase):
    def test_celebrate_window_is_1_hour_and_rolls_new_year_2027_to_2028(self):
        self.assertEqual(extras.EVENT_CELEBRATE_S, 3600)
        ny = {
            "id": "ny", "name": "Новый год", "date": "2027-01-01", "time": "00:00",
            "icon": "tree", "color": "30d0ff", "yearly": True, "enabled": True,
        }
        # During 00:00..01:00 on Jan 1, 2027: celebrating, date remains 2027-01-01.
        for mins in (0, 2, 30, 59):
            now = datetime(2027, 1, 1, 0, mins, 30)
            ph, _ = extras.event_phase(ny, now)
            self.assertEqual(ph, "celebrate")
            self.assertEqual(extras.event_target_datetime(ny, now), datetime(2027, 1, 1, 0, 0))

        # At 01:00:01 on Jan 1, 2027: celebration ended -> rolls to 2028-01-01!
        after_1h = datetime(2027, 1, 1, 1, 0, 1)
        self.assertEqual(extras.event_target_datetime(ny, after_1h), datetime(2028, 1, 1, 0, 0))
        ph_after, days_after = extras.event_phase(ny, after_1h)
        self.assertEqual(ph_after, "days")
        self.assertEqual(days_after, 364)

    async def test_get_events_and_preview_roll_2027_to_2028_on_disk_even_when_inactive(self):
        # Owner's exact scenario: daytime Jan 1, 2027, Events active=False (e.g. Sleep/Clock took over).
        daytime_jan1 = datetime(2027, 1, 1, 12, 30, 0)
        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp) as t:
            extras.save_events({
                "active": False, "font": "pixel", "color": "ffb020", "duration": 8,
                "items": [{
                    "id": "ny", "name": "Новый год", "date": "2027-01-01", "time": "00:00",
                    "icon": "tree", "color": "", "yearly": True, "enabled": True,
                }],
            })
            with mock.patch.object(main, "_now_local", lambda: daytime_jan1), \
                    mock.patch.object(main, "_ui_lang", lambda *a: "ru"):
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    r = await client.get("/api/events")
                    self.assertEqual(r.status_code, 200)
                    item = r.json()["state"]["items"][0]
                    self.assertEqual(item["date"], "2028-01-01")
                    self.assertEqual(item["phase"], "days")
                    self.assertEqual(item["days"], 364)
                    self.assertFalse(item["today"])

            # Verify events.json on disk was persisted with 2028-01-01!
            on_disk = json.loads((t / "events.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["items"][0]["date"], "2028-01-01")

    async def test_moscow_timezone_under_system_utc_rolls_at_01_00_msk_not_utc(self):
        """Docker containers run with system TZ=Etc/UTC while kLed settings use Europe/Moscow (+03:00)."""
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Etc/UTC"
            if hasattr(real_time, "tzset"):
                real_time.tzset()
            with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp) as t:
                (t / "settings.json").write_text(
                    json.dumps({"tz": "Europe/Moscow", "brightness": 80, "power": True, "speed": 25, "flip": False, "lang": "ru"}),
                    encoding="utf-8",
                )
                extras.save_events({
                    "active": False, "font": "pixel", "color": "ffb020", "duration": 8,
                    "items": [{
                        "id": "ny", "name": "Новый год", "date": "2027-01-01", "time": "00:00",
                        "icon": "tree", "color": "", "yearly": True, "enabled": True,
                    }],
                })
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    # 1) 2026-12-31 21:30 UTC == 2027-01-01 00:30 Europe/Moscow -> celebrating!
                    utc_00_30_msk = datetime(2026, 12, 31, 21, 30, 0, tzinfo=timezone.utc)
                    with mock.patch.object(
                        main, "_now_local",
                        lambda: utc_00_30_msk.astimezone(main.ZoneInfo(main._tz_name())).replace(tzinfo=None),
                    ):
                        r_cel = await client.get("/api/events")
                        it_cel = r_cel.json()["state"]["items"][0]
                        self.assertEqual(it_cel["phase"], "celebrate")
                        self.assertTrue(it_cel["today"])
                        self.assertEqual(it_cel["date"], "2027-01-01")

                    # 2) 2026-12-31 22:05 UTC == 2027-01-01 01:05 Europe/Moscow -> rolled to 2028-01-01!
                    utc_01_05_msk = datetime(2026, 12, 31, 22, 5, 0, tzinfo=timezone.utc)
                    with mock.patch.object(
                        main, "_now_local",
                        lambda: utc_01_05_msk.astimezone(main.ZoneInfo(main._tz_name())).replace(tzinfo=None),
                    ):
                        r_next = await client.get("/api/events")
                        it_next = r_next.json()["state"]["items"][0]
                        self.assertEqual(it_next["date"], "2028-01-01")
                        self.assertEqual(it_next["phase"], "days")
                self.assertEqual(extras.load_events()["items"][0]["date"], "2028-01-01")
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(real_time, "tzset"):
                real_time.tzset()

    def test_leap_year_2028_02_29_yearly_rolls_cleanly_without_value_error(self):
        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp):
            st = {
                "active": False, "font": "pixel", "color": "ffb020", "duration": 8,
                "items": [{
                    "id": "leap", "name": "День рождения 29 фев", "date": "2028-02-29", "time": "00:00",
                    "icon": "cake", "color": "", "yearly": True, "enabled": True,
                }],
            }
            extras.save_events(st)
            st = extras.load_events()

            # At 2028-02-29 00:45 -> still celebrating on Feb 29, 2028.
            self.assertFalse(extras.sync_yearly_event_dates(st, datetime(2028, 2, 29, 0, 45, 0)))
            self.assertEqual(st["items"][0]["date"], "2028-02-29")
            self.assertEqual(extras.event_phase(st["items"][0], datetime(2028, 2, 29, 0, 45, 0))[0], "celebrate")

            # At 2028-02-29 01:00:05 -> rolls cleanly to valid ISO date 2029-02-28 (no ValueError!).
            self.assertTrue(extras.sync_yearly_event_dates(st, datetime(2028, 2, 29, 1, 0, 5)))
            self.assertEqual(st["items"][0]["date"], "2029-02-28")
            reloaded = extras.load_events()
            self.assertEqual(reloaded["items"][0]["date"], "2029-02-28")

    async def test_active_single_yearly_event_exits_fireworks_after_1h_into_2028_countdown(self):
        base_now = datetime(2027, 1, 1, 0, 59, 55)  # 5 s before 1-hour fireworks window ends
        ny = {
            "id": "ny", "name": "НГ", "date": "2027-01-01", "time": "00:00",
            "icon": "tree", "color": "30d0ff", "yearly": True, "enabled": True,
        }
        with tempfile.TemporaryDirectory() as tmp:
            async with _Scenario(tmp, [ny], base_now, duration=5) as sc:
                await main._push_events(force=True)
                await sc.settle()
                self.assertEqual(extras.load_events()["sub_stage"], "celebrate")
                self.assertEqual(sc.bridge.displays[-1]["name"], "event_cel.gif")

                # Advance 25 s across 01:00:00 -> date rolls to 2028-01-01 and panel transitions to title -> days!
                self.assertTrue(await sc.tick_until(
                    lambda st: st.get("sub_stage") == "days" and st["items"][0]["date"] == "2028-01-01",
                    max_ticks=600,
                ))
                self.assertEqual(extras.load_events()["items"][0]["date"], "2028-01-01")

    async def test_sleep_wake_rolls_yearly_new_year_2027_to_2028_even_when_events_inactive(self):
        # Owner's overnight scenario: Sleep mode turned screen off at 00:30 (during 1h celebration)
        # and woke up at 07:00 on Jan 1, 2027 while Events was inactive.
        wake_now = datetime(2027, 1, 1, 7, 0, 5)
        with tempfile.TemporaryDirectory() as tmp, _IsolatedDataDir(tmp):
            clock = _FakeTime()
            fake_bridge = _FakeBridge(clock)
            extras.save_events({
                "active": False, "font": "pixel", "color": "ffb020", "duration": 8,
                "items": [{
                    "id": "ny", "name": "Новый год", "date": "2027-01-01", "time": "00:00",
                    "icon": "tree", "color": "", "yearly": True, "enabled": True,
                }],
            })
            extras.save_sleep({
                "enabled": True, "sleep_at": "00:30", "wake_at": "07:00",
                "days": [0, 1, 2, 3, 4, 5, 6], "dim_min": 0, "restore_last": True,
                "runtime": {"mode": "off", "sleep_applied": True, "dim_level": -1, "last_key": ""},
            })
            with mock.patch.object(main, "_now_local", lambda: wake_now), \
                    mock.patch.object(main, "bridge", fake_bridge), \
                    mock.patch.object(main, "_sleep_holding", True):
                await main._sleep_tick()
            self.assertEqual(extras.load_events()["items"][0]["date"], "2028-01-01")


if __name__ == "__main__":
    unittest.main()

# kLed

[![Release](https://img.shields.io/github/v/release/flipperrok/kLed?color=0071e3)](https://github.com/flipperrok/kLed/releases)
[![License](https://img.shields.io/badge/license-MIT-30d158.svg)](LICENSE)
[![Gateway firmware](https://img.shields.io/badge/gateway%20firmware-v2.9.0-ff9f0a.svg)](firmware/kled_gateway)
[![Docker](https://img.shields.io/badge/docker-compose-0a84ff.svg)](docker-compose.yml)
[![Docker Hub](https://img.shields.io/docker/v/flipperrok/kled?label=docker%20hub&color=0a84ff)](https://hub.docker.com/r/flipperrok/kled)

**Self-hosted web controller + ESP32 Wi‑Fi ↔ BLE gateway** for **PixelJoy LED matrix panels** (`64×16`, `AC6951C`, tested on `P0AE_E721`, firmware `1.8.9`).

No custom firmware is flashed onto the LED panel: every frame, font, animation, clock, forecast, astronomy screen and schedule is rendered on the server and sent to the panel over its stock BLE protocol.

![kLed panel modes](docs/images/panel-modes.png)

```
Browser / PWA  ──►  kLed Docker container (:8088, embedded BLE bridge)  ──►  LAN HTTP  ──►  ESP32 BLE gateway (:80)  ──►  BLE  ──►  64×16 panel
                                                                          └─►  (or local BLE on a macOS / Linux host, no ESP32 needed)
```

> **Language:** the interface is **English by default**; Russian appears only after you pick **RU** in the top-right selector (`EN / RU`). The choice is remembered in the browser (`localStorage`), saved on the server, and synced to the ESP32 gateway (e‑paper / OLED / captive portal and panel labels). Русская версия README: [README.ru.md](README.ru.md).

---

## Quick start (Docker)

The BLE bridge that talks to the ESP32 gateway is **built into the container** (`BLE_BRIDGE_URL=embedded`) — there is nothing else to run on the host.

**Pull the prebuilt image from Docker Hub** (`linux/amd64` + `linux/arm64`, public — no login needed):

```bash
docker pull flipperrok/kled:latest        # or pin a release: flipperrok/kled:v0.19.1
docker run -d --name kled --restart unless-stopped \
  -p 8088:8080 \
  -e BLE_BRIDGE_URL=embedded -e DATA_DIR=/data \
  -e TZ=Etc/UTC \
  --add-host=host.docker.internal:host-gateway \
  -v "$PWD/data:/data" \
  flipperrok/kled:latest
```

**Or build from source with Docker Compose:**

```bash
git clone https://github.com/flipperrok/kLed.git
cd kLed
docker compose up -d --build
```

If you cloned the repo and prefer the prebuilt image over a local build: `docker compose pull && docker compose up -d` (the compose file references `flipperrok/kled:latest`; override with `KLED_IMAGE=...`).

Open **<http://localhost:8088>** (the external port is set by `KLED_PORT`, default `8088`).

All user data — settings, pixel-art gallery, events, alarms, playlist, MQTT config and the gateway address — is stored in `./data` (`/data` inside the container).

> Close the PixelJoy mobile app before connecting: the panel accepts only one active BLE connection at a time. The **Disconnect** button in the web header releases the panel back to the phone.

---

## Screenshots

| Scenes (18 seamless animations) | Clock (6 pixel styles, English weekdays by default) |
|---|---|
| ![Scenes](docs/images/web-ui-scenes.png) | ![Clock](docs/images/web-ui-clock.png) |

| Weather (Open‑Meteo) | Astronomy & daylight (offline NOAA, 12×12 Moon) |
|---|---|
| ![Weather](docs/images/web-ui-weather.png) | ![Astronomy](docs/images/web-ui-astro.png) |

| Ecology, UV & geomagnetic Kp | Presets & Pomodoro |
|---|---|
| ![Ecology](docs/images/web-ui-eco.png) | ![Presets](docs/images/web-ui-presets.png) |

| Smart Home, MQTT & Home Sensors | Settings, gateway & 1‑click USB flashing |
|---|---|
| ![Smart Home](docs/images/web-ui-smart-home.png) | ![Settings](docs/images/web-ui-settings.png) |

| Events & countdowns | Text effects |
|---|---|
| ![Events](docs/images/web-ui-events.png) | ![Text](docs/images/web-ui-text.png) |

<img src="docs/images/web-ui-mobile.png" alt="kLed on a phone" width="300">

### Live panel examples

| Weather | Astronomy | Ecology | Alarm sunrise |
|---|---|---|---|
| ![Weather animation](docs/images/panel-weather.gif) | ![Astronomy animation](docs/images/panel-astro.gif) | ![Ecology animation](docs/images/panel-eco.gif) | ![Alarm animation](docs/images/panel-alarm.gif) |

---

## ESP32 BLE gateway (`firmware/kled_gateway`)

An ESP32 board sits next to the panel, joins your **2.4 GHz Wi‑Fi** and keeps a fast, always-on BLE link to the matrix. All gateway screens default to **English** and switch to Russian only when the kLed UI language is set to RU.

### Supported boards (with and without a display)

Ready profiles are defined in `firmware/kled_gateway/platformio.ini`. On headless boards the display code is completely compiled out and does not touch GPIO/SPI/I2C pins:

| PlatformIO profile (`-e`) | Board | Display | Notes |
|---|---|---|---|
| `lilygo-t3s3-epaper` *(alias `tlora-t3s3`)* | **LilyGo T3S3 V1 E‑Paper** (`ESP32-S3`, 4 MB flash, PSRAM) | Built-in **2.13" E‑Paper** (`DEPG0213BN`) | Two-card dashboard: IP, kLed status, panel name, Wi‑Fi and BLE RSSI in dBm, auto-alarm status |
| `esp32-headless` | **Classic ESP32** (`ESP32-WROOM-32`, `DevKitC`, `NodeMCU-32S`) | None | Universal build, no PSRAM required |
| `esp32s3-headless` | **ESP32‑S3** (`DevKitC-1`, `SuperMini`) | None | USB‑CDC, no PSRAM requirement |
| `esp32c3-headless` | **ESP32‑C3** (`SuperMini`, `DevKitM-1`) | None | Compact single-core RISC‑V boards |
| `esp32-oled` | **Classic ESP32 + I2C OLED 0.96" / 1.3"** (`SSD1306`, `128×64`, `0x3C`) | I2C OLED `128×64` | I2C bus probe at boot: stays in headless mode if no display is attached |

> All profiles use `min_spiffs.csv` with two OTA slots and support wireless firmware updates. For `esp32-oled`, custom I2C pins can be passed via `build_flags` (`-DOLED_SDA_PIN=21 -DOLED_SCL_PIN=22`); an optional status LED on any board via `-DKLED_STATUS_LED_PIN=2`.

### First flash over USB (two options)

1. **One click in the browser (`Web Serial`, no Python or PlatformIO):**
   - Open the standalone flasher **<https://flipperrok.github.io/kLed/>** or **Settings → Flash ESP32 over USB from browser** inside kLed (Chrome / Edge / Brave / Opera).
   - Plug the board in via USB, pick the board profile and press **Flash over USB** — the browser writes the clean factory image `v2.9.0` at address `0x0`.
   - Right after flashing, **Improv Wi‑Fi Serial** scans 2.4 GHz networks: enter the password and the board sends its new IP straight to the kLed settings.

   ![Web Serial flasher](docs/images/web-flasher.png)

2. **Build from source with PlatformIO:**
   ```bash
   cd firmware
   python3 -m venv .venv
   ./.venv/bin/pip install platformio

   cd kled_gateway
   ../.venv/bin/pio run -e esp32-headless            # build
   ../.venv/bin/pio run -e esp32-headless -t upload  # flash over USB
   ```
   To rebuild all five clean public factory images (`web/firmware/*.factory.bin.gz`, guaranteed without `secrets.h` and with host paths scrubbed) run `./firmware/build_web_firmware.sh`.

### Wi‑Fi setup (three ways)

> ESP32 / ESP32‑S3 / ESP32‑C3 support **2.4 GHz Wi‑Fi only**.

0. **USB cable from the browser (`Improv Wi‑Fi Serial`):** the **Configure Wi‑Fi over USB** button in Settings scans 2.4 GHz networks, sends the password and links the gateway IP to kLed automatically.
1. **Built-in access point (Captive Portal, no code editing):**
   - On first boot (or if the saved router is unreachable for 20 seconds) the gateway starts an open Wi‑Fi AP **`kLed-Gateway-XXXX`**.
   - Connect to it from a phone or laptop — the setup page opens at **`http://192.168.4.1`** (list of discovered 2.4 GHz networks with RSSI in dBm and a password field; English by default, RU after selecting Russian).
   - Press **Save & connect**: settings are stored in NVS, the gateway joins the router and shows the obtained LAN IP on screen right away (it also answers at `http://kled-gateway.local`).
   - Change Wi‑Fi later at `http://<gateway-ip>/wifi`.
2. **Optional at build time (`secrets.h`):**
   ```bash
   cp include/secrets.example.h include/secrets.h
   ```
   Fill in `WIFI_SSID` and `WIFI_PASS` in `include/secrets.h` (git-ignored) to connect right after flashing; settings saved later to NVS take priority.

### Connecting in the web UI and wireless updates (OTA)

1. Open **Settings → BLE gateway (ESP32)**, enter the gateway IP (or `kled-gateway.local`) and press **Save**.
2. Press **Find panel**, choose the discovered PixelJoy matrix and press **Connect** — the gateway stores the panel in NVS and reconnects automatically.
3. Future firmware updates go over the air: press **Update to v2.9.0 over Wi‑Fi (1 click)** right inside the gateway card when an older gateway is connected, or press **OTA .bin** and choose an OTA image (`kled-gateway-<profile>-v2.9.0-ota.bin`, `/api/gateway/webflash/<profile>/ota.bin`, or `.pio/build/<profile>/firmware.bin`; CLI: `curl -F "firmware=@firmware.bin" http://<gateway-ip>/ota`).

### Autonomous Sleep mode and alarms on the gateway

kLed syncs alarms (`op=sync_alarms`) and the **Sleep mode** schedule (`op=sync_sleep`) separately into the ESP32 NVS, and the board keeps time via NTP. If the kLed server is off or restarting, the gateway **autonomously** handles both: Sleep mode dims and turns the panel off at bedtime and wakes it at wake-up time; alarms fade in the selected sunrise animation before the alarm time and show crisp pixel time `HH:MM` after the ring. An alarm always overrides Sleep mode and can wake the panel inside the sleep window.

---

## Direct Bluetooth connection without ESP32 (optional)

If the matrix is next to a macOS or Linux host and you do not use an ESP32:

```bash
cd bridge
./run.sh   # starts a local BLE bridge on 127.0.0.1:8765 (Linux + Docker: BRIDGE_HOST=0.0.0.0 ./run.sh)
```

Set `BLE_BRIDGE_URL: http://host.docker.internal:8765` in `docker-compose.yml` and choose the **Local BLE** transport in **Settings**.

---

## Features (`kLed v0.19.1` · gateway firmware `v2.9.0`)

- **Bilingual UI (English primary)** — an `EN / RU` selector in the header, remembered in `localStorage` and saved on the server; Russian is shown only after explicit selection. The language is synced to the ESP32 gateway (`set_lang` over `/gateway/lang`), so the e‑paper/OLED dashboard, captive portal and server-rendered panel labels (weekday, Astro, Eco, events, status presets) default to English and switch to Russian on demand.
- **Two-font pixel system (`app/fonts.py`)** — exactly two faces with zero grey anti-aliasing: the main system face *TerminusPixel16-Bold* and the compact 5×6 telemetry bitmap used only for the two telemetry lines in Astronomy and Ecology, which always fit and never scroll. Horizontal scrolling in *TerminusPixel16-Bold* is used only by Text, Events, Reminders and Home Assistant notifications; every other surface (clocks, timer, presets and Pomodoro, home sensors, finance, weather, astronomy, ecology, alarms/splash) fits statically, using the compact strikes of the same face (16/14/12/10/8 px) when a line is wider than 64 px; weather keeps the compact v0.17.3 strikes (14 px temperature, 12 px daily max/min). Legacy font configs normalise to `pixel`; all glyphs and colons keep at least one blank column so text never sticks together.
- **Text** — up to 600 characters, auto mode (short text is centered, long text scrolls smoothly), rainbow, loop / once, and 10 server-side effects (blink, typewriter, slide, decode, scanline, wave, pulse, glitch, hue, reveal).
- **Clocks** — 6 pixel styles with tabular `Terminus Pixel Bold` digits: *Minimal*, *With seconds*, *Day of week*, *Seconds + day*, *Analog*, *Day progress*.
- **Weather** — Open‑Meteo forecast (90+ built-in cities plus search for any city worldwide, localized results), alternating current temperature and daily max/min screens with the same animated current-weather icon. **Screen interval is configurable in seconds** (quick presets 5 / 8 / 12 / 20 s + custom 2–120 s, default 8 s) and applies to both the preview and the panel GIF.
- **Astronomy & daylight** — fully offline NOAA solar math for the city coordinates from Weather: sunrise/sunset (`↑ HH:MM / ↓ HH:MM`), daylight duration with daily gain/loss and a spherical `12×12` pixel Moon phase with illumination percentage. **Screen interval is configurable in seconds** (5 / 8 / 12 / 20 s quick presets + custom 2–120 s, default 8 s).
- **Ecology, UV & magnetic field (`app/eco.py`)** — 3 rotating screens with no API keys (Open‑Meteo Air Quality + NOAA SWPC): `EAQI` air quality and `PM2.5`, UV index (`0..11+`) and planetary `Kp` index with a 9-segment geomagnetic storm bar (`G1–G5`).
- **Home Assistant / MQTT Auto‑Discovery, webhooks & Home Sensors (`app/ha_mqtt.py`)** — a built-in async MQTT 3.1.1 client (no external libraries) registers the `kLed Panel` device in Home Assistant (power, brightness, active mode select, Wi‑Fi and BLE RSSI), accepts pop-up notifications over any active screen (`POST /api/notify` and MQTT topic `<prefix>/notify`) and shows up to 4 configurable room/outdoor sensor cards (also available as a Playlist step).
- **One-click ESP32 flashing & Wi‑Fi OTA (`Web Serial` + `Improv Wi‑Fi Serial` + built-in OTA)** — clean firmware `v2.9.0` images for all 5 board profiles are bundled into the container: flash a new board over USB from Settings, or upgrade an existing `v2.6.x` / `v2.8.x` gateway to `v2.9.0` in one click over Wi‑Fi without plugging in a cable.
- **8-slot SHA‑256 panel flash cache & PSRAM L2 gateway cache (`bridge/bridge.py`, `firmware/kled_gateway`)** — rotates 8 GIF slots (`dyn000001..dyn000008`) and 8 PNG slots (`img000001..img000008`) on the panel's internal SPI flash with LRU eviction. Repeating screens across Events rotation and Playlist steps switch instantaneously via `SHOW_IMG → SHOW_GIF` with **zero `CMD_SEND_FILE` flash writes** (`0 B` over BLE), while ESP32‑S3 boards with PSRAM also keep up to 28 media payloads (640 KB) in L2 RAM (`show_by_hash`) and stream cold uploads over single-request binary `POST /panel/show_media` (NimBLE `7.5–12.5 ms` connection interval + adaptive `2M PHY`).
- **Events** — countdowns with per-event `On` enable/disable toggles (disabled events stay in `events.json` without being deleted), unified `14×14` icons (gift, tree, cake, case, heart, star, balloon) and yearly repeat (`Yearly` checkbox), redesigned to the approved preview:
  - **Screen interval, s** (`Смена экранов, с`) — configurable per-screen duration from **5 to 60 s** (default **8 s**, EN/RU, saved on the server and clamped on validation);
  - **Continuous countdown, min before event** (`Непрерывный отсчёт, мин до события`) — **0–120 min** (default **10**, `countdown_lead_min` in `events.json`, old files migrate to 10, `0` disables). When the nearest upcoming event is within this window (`0 < seconds_left <= N * 60`), Events pins to that event and shows a non-stop `icon + HH:MM:SS` countdown without switching to other events, titles or day screens until the exact target `00:00:00`; long countdowns are split into chained ≤25.5 KB local GIF segments (60 s each), the next segment is prefetched and staged in an inactive panel slot and switched at the boundary with a tiny `/show`, so seconds never pause, skip or repeat; fireworks start exactly at the target;
  - **single compiled GIF for `>= 24 h` events + strict `< 24 h` FSM** — every `>= 24 h` (or past) event is compiled into **one** self-contained GIF (`Title → Icon & N days`, `<= 25.5 KB`, RLE-merged static holds split at `<= 30,000 ms` / `3000 cs` for AC6951C `int16_t` safety, full scroll exit before the next section, and readable cold-upload `prime_b64` at `x=1` for scrolling titles `> 64 px`), cutting mid-event BLE transitions to zero and letting a single enabled `>= 24 h` event loop in hardware with **0 BLE packets** until the day count decrements; `< 24 h` events play `title → live HH:MM:SS count_gif → next event` with no early switching;
  - a day or more ahead — scrolling/static title first, then `Icon + day count`; within 24 hours — title first, then an exact **N-second** live per-second `Icon + HH:MM:SS` countdown aligned to the second boundary; at `00:00:00` — 1 hour of festive fireworks with a shimmering event title (after which `Yearly` events automatically roll their date to the next year);
  - event title and icon + day term use `TerminusPixel16-Bold` at 16 px; the live `HH:MM:SS` countdown uses the compact `TerminusPixel16-Bold` strike at 14 px with 1 px tracking, so all digits and colons (e.g. `17:23:48`) fit the 48 px term box with a clear blank column between glyphs and never stick together;
  - **local countdown GIF + staged transitions** — the live `<24 h` countdown is rendered as ONE pre-rendered GIF (one `HH:MM:SS` frame per second with 1000 ms GIF delays, fitting the 25.5 KB cap), so the panel ticks seconds locally without per-second BLE jitter; while the current screen plays, the next screen's media is prefetched, cached and uploaded into an inactive panel slot (`POST /stage`), then switched at the exact boundary by a tiny `POST /show` command (`POST /image` + `/gif` still work for direct mode). The countdown never emits a `00:00:00` frame and switches to the fireworks celebration right at the target; only a 200 ms anti-wrap guard remains instead of the old 3 s/12 s hold tails that looked like freezes; starting Events as a Playlist step resets the FSM to the event title.
- **Pixels & drawing gallery** — a `64×16` editor with a calibrated 16-color LED palette, server-side gallery (`pixel_gallery.json`), instant display on the panel and adding your drawings to the Playlist. The editor uses the same shared **16-color palette picker** (4×4 grid, EN/RU) as every color control in the web UI: Text, Clocks, Timer, Events, Reminders, Smart Home notifications and Home Sensors; saved custom colors keep rendering and can still be chosen via “Custom color…”.
- **Playlist** — automatic carousel of modes with configurable step duration: clock, weather, astronomy, ecology, home sensors, events, finance, scenes, statuses and saved Pixel drawings.
- **Scenes** — 18 seamless procedural `64×16` animations (Aurora, Plasma, Spiral, Nebula, Lava Lamp, Stripes, Equalizer, Radar, DNA, Heart, Bounce, Matrix, Stars, Fire, Thunderstorm, Snowfall, Meteors, Fireflies).
- **Presets & Pomodoro** — quick statuses (*BUSY*, *MEETING*, *FREE*) and a *POMODORO* focus timer with editable status text and an automatic finish action.
- **Sleep mode (`Режим сна`)** — a separate iPhone-like sleep schedule that only controls automatic panel screen off/on: bedtime and wake-up times, days of the week (wake-up days), optional wind-down dimming (5–60 min before bedtime) and “restore previous screen” after wake-up. Sleep mode is stored in its own `sleep.json`, configured in its own tab, and synced to the ESP32 gateway separately from alarms; legacy night-mode settings migrate automatically.
- **Alarms / Sunrise** — independent from Sleep mode: 4 animated sunrise GIFs with live `HH:MM`, configurable lead time and target brightness. An alarm always overrides Sleep mode and wakes the panel even inside the sleep window; after dismissal the panel returns to Sleep mode if the window is still active.
- **Timer**, **scheduled Reminders** (pop over the active mode with a bell) and **Finance** (currency and crypto rates).
- **One-click backup** (`Settings → Backup`) — full export/import of all drawings, events, alarms, reminders, playlist, sensor cards, MQTT and settings in a single `.json` file.
- **PWA for phones** — install to the iOS / Android home screen when served over HTTPS (Nginx Proxy Manager / Cloudflare Tunnel / Tailscale).

### Webhook example

```bash
curl -X POST http://localhost:8088/api/notify \
  -H 'Content-Type: application/json' \
  -d '{"text":"Print finished!","icon":"print","color":"00d4ff","duration":12}'
```

---

## Repository layout

```
app/            FastAPI server (rendering, modes, storage, Home Assistant / MQTT)
web/            Web UI (HTML/CSS/JS, PWA, i18n EN/RU, Web Serial flasher, bundled firmware)
flasher/        Standalone Web Serial flasher page (GitHub Pages: flipperrok.github.io/kLed)
bridge/         BLE bridge and embedded gateway proxy (bridge.py)
firmware/       ESP32 gateway sources (PlatformIO) + clean public build script
docs/images/    Screenshots and animated panel previews used in this README
data/           Runtime data volume (settings, gallery, events, etc. — ignored by git)
```

## Release history

- **v0.19.1** *(gateway firmware **v2.9.0**)* — **Playlist** steps of type `events`, `sensors` and `finance` no longer show the **Duration, s** (`Длительность, с`) field and ignore any legacy `duration` value: they finish the current event/card full screen cycle before advancing to the next step, while all other step types keep their configurable duration. Legacy `duration` values on those three step types are dropped on load and migrated out on the next save; gateway firmware remains `v2.9.0`. Verified by 134 unit tests (`tests/test_playlist_and_scroll_boundaries.py`).
- **v0.19.0** *(gateway firmware **v2.9.0**)* — end-to-end Events, BLE flash-cache and ESP32 gateway optimization across 4 stages: **(1) single compiled GIF per `>= 24 h` event (`app/extras.py`, `app/main.py`)** — `build_event_full_days_media` compiles `Title → Icon & N days` into one `<= 25,500 B` GIF (RLE holds `<= 30,000 ms` / `3000 cs`, full scroll exit to blank before the next stage, readable `x=1` `prime_b64` on cold uploads of scrolling titles such as `"Новый год !"` / `"Рождество !"`, and **0-BLE** hardware looping when only 1 `>= 24 h` event is enabled until the day count changes), plus 3 `v0.18.0` fixes (`sub_stage` included in `/api/panel/live` key with full combined sprite in `/api/panel/live/sprite`, 1-frame static screens routed as PNG via `POST /image`, and `_events_lock` serialization across `PUT /api/events` and `POST /api/events/show`); **(2) 8-slot SHA‑256 LRU panel flash cache (`bridge/bridge.py`, `bridge/gateway.py`)** — expands panel slot rotation from 4 to **8 GIF slots** (`dyn000001..dyn000008`) and **8 PNG slots** (`img000001..img000008`), turns identical active GIF pushes into a 0-command no-op, switches cached Events and Playlist steps via `SHOW_IMG(prime_slot) → SHOW_GIF(dyn_slot)` with **zero `CMD_SEND_FILE` flash writes** from Cycle 2 onward (saving ~99% of SPI-flash wear), resets cleanly on BLE disconnect/reconnect, and remains backward-compatible with `v2.6.3` / `v2.8.2` `/rpc` gateways and Local BLE; **(3) ESP32 BLE gateway firmware `v2.9.0` (`firmware/kled_gateway`)** — pins `displayTask` to Core 0 idle priority with partial E‑Paper refreshes, `epd.powerOff()`, a 3 s post-BLE quiet window and removal of the `±1 dBm × 5` RSSI redraw trigger (state changes draw immediately; RSSI polls every 60 s and redraws signal bars at most every 25 min with a full anti-ghost refresh every 12th draw), upgrades NimBLE to `7.5–12.5 ms` connection interval (`updateConnParams(6, 10, 0, 1200)`), live `getMTU()` after `getService()`, adaptive **2M PHY** at `RSSI >= -78 dBm` (1M fallback `<= -82 dBm`), zero-copy stack `0xA2` packet assembly without `delay(2)` / `delay(30)` stalls, adaptive 6-packet / 20 ms windowing, single-request binary `POST /panel/show_media`, atomic `show_cached`, and a 28-entry / 640 KB **PSRAM L2 media cache** (`show_by_hash`), plus 1-click Wi‑Fi OTA upgrade from Settings (`POST /api/gateway/ota/builtin`, `GET /api/gateway/webflash/<board>/ota.bin`). Verified by 125 unit & AC6951C hardware-simulation tests (`tests/test_v019_events_and_gateway_cache.py`).
- **v0.18.0** — per-event **enable/disable toggles (`enabled`)** without deleting events plus reliable **1-hour `yearly` date rollover**: **(1) per-event `On` / `Вкл` toggle** — every event now stores `"enabled": bool` (defaulting to `True` when migrating legacy `events.json` and backups) across `GET/PUT /api/events` and `GET/POST /api/backup`; disabled events stay in `events.json` in place with dimmed, still-editable UI rows (`.ex-row.off`), while only enabled events participate in `_push_events` rotation, `countdown_lead_min` continuous countdowns, climax priority, Playlist `events` steps and preemptions (skipping cleanly when 0 events are enabled), Home Assistant `events` mode, `/api/panel/live*` and `/api/events/preview`; disabling the active on-screen event immediately invalidates the prefetch cache and switches the panel to the next enabled event, and disabling all events cleanly stops Events and blanks the panel; **(2) 1-hour fireworks window & guaranteed `yearly` rollover** — reduced `EVENT_CELEBRATE_S` from 24 hours (`86400 s`, which kept New Year celebrating all day Jan 1 and blocked rollover to next year) to **1 hour (`3600 s`)**, added `_now_local()` timezone-aware `sync_yearly_event_dates` sync across server startup, Sleep mode wake-up, background ticker (even while inactive/asleep), `_push_events`, `_playlist_tick`, `GET/PUT /api/events`, `/api/events/preview`, `/api/panel/live*` and `/api/backup*`, removed OS-timezone-dependent naive `.timestamp()` calls in `sorted_events`, enabled clean leap-year `02-29` rollover (`2028-02-29` → `2029-02-28` without `ValueError`), and added automatic `evLoad()` refresh in open browser tabs once celebration ends. Added `tests/test_event_enabled_and_yearly.py` (118 tests pass); gateway firmware remains `v2.8.2`.
- **v0.17.17** — AC6951C firmware-verified Events & BLE timing hardening across all 6 hardware laws (`P0AE_E721` `64×16` + single-threaded ESP32 Wi-Fi↔BLE gateway `v2.8.2`): **(1) `int16_t` GCE delay overflow fix** — AC6951C's GIF timer computes `int16_t(delay_cs * 10 + tag_03 - 450)` (overflowing negative to `0 ms` above `32,767 ms`), so RLE-merged holds (`_merge_identical_timed`, `_encode_gif`, `presets._encode_gif_raw`, `textfx._encode_gif_raw`) now split/clamp frames at `<= 30,000 ms` (`3000 cs`) keeping `duration = 33..60 s` exact; **(2) `+100 ms` `SHOW_GIF` startup compensation** — accounts for AC6951C `mode_switch` case 2 framebuffer clear + `now_ms + 100` delay in both `first_delay_ms` phase lock and GIF screen durations; **(3) single-RPC balanced `12 s` continuous countdown segments** (`EVENT_CONT_SEGMENT_S = 12`, `EVENT_CONT_MAX_TAIL_S = 13`, `plan_event_cont_ticks`) — every segment is `7..13` frames (`<= 3,468 B <= 3,500 B` single-RPC `upload_small`, ~6.9 KB ESP32 heap instead of 53 KB, zero 2.8 s multi-chunk freezes and zero 1–6 s runt tails before `00:00:00`); **(4) byte-calibrated linear BLE latency model + `prime_b64` in `POST /gif`** — replaces the uncalibrated scalar upload estimate with `0.12 + bytes / 9000` scaled by live EMA measurements and optional custom `prime_b64` override when an upload crosses an integer second boundary; **(5) instant full-screen `00:00:00` fireworks burst** — shifts initial `build_event_celebrate_media` phase (`EVENT_FIREWORK_PHASE_S = 0.80`) so frame 0 and its `SHOW_IMG` prime open on a bright multi-rocket burst right at `00:00:00 ± 0.25 s` with zero BLE traffic during the 3-minute climax. Verified by 108 byte-proportional BLE & AC6951C hardware-law unit tests; gateway firmware remains `v2.8.2`.
- **v0.17.16** — crystal-uniform local hardware GIF countdowns without background `/stage` plus automatic `SHOW_IMG -> SHOW_GIF` priming and live-preview caching: fixed uneven 1 Hz Wi-Fi/ESP32/BLE PNG ticks and the `11:59 -> 10:59` boundary freezes seen on physical AC6951C panels (`"тестовый"` 65 px scrolling title + 5 s countdown). Both rotation countdown screens (`count_gif`, 5–60 s, ~1.3–2.2 KB) and continuous countdown windows (`cont_gif`, 90-second segments ≤22 KB — only 7 uploads across 10 min instead of 600 flash writes) now run on AC6951C's internal 1.000 s crystal timer with **zero BLE traffic while playing** (`POST /stage` stays disabled) and `first_delay_ms` wall-clock phase lock across joins. `bridge/bridge.py` (`POST /gif`, `/text`, `/text/fx`) automatically primes frame 0 via `SHOW_IMG` (`opUploadSmall`, ~120 ms) whenever leaving GIF mode or uploading >3.5 KB so frame 0 illuminates immediately and AC6951C always receives a real `IMG (8) -> GIF (2)` mode transition. `/api/panel/live` and `/api/panel/live/sprite` now cache multi-frame Event sprites, memoize 1 Hz countdown frames, keep `events:cdtitle` stable even when `<60 s` remain, omit unused sprite builds in BLE prefetch (`include_sprite=False`), and read embedded `panel.info()` in-memory without ASGI round-trips. Verified by 105 unit & strict AC6951C hardware-law tests; gateway firmware remains v2.8.2.
- **v0.17.15** — unbroken scrolling lines across Events and Playlist plus `countdown_lead_min` priority in Playlist: **Screen interval, s** (`duration`, e.g. 5 s) never interrupts a scrolling event title (such as `"Новый год !"`) or scrolling day term before it completely disappears behind the left edge (both in live playback and in subsampled `/api/events/preview` GIFs). **Playlist** now enforces *"do not start the next step until the current screen/scroll finishes"*: an `events` step completes its full title scroll plus its paired countdown (capped at Events `Screen interval, s`) or day term before advancing and rotates to the next event on subsequent cycles; a scrolling `text` step (now selectable directly in Playlist too) finishes its current full pass; multi-screen Weather, Astronomy, Ecology, Home Sensors and Finance steps finish their active screen boundary; and when an event enters its `countdown_lead_min` window (or first 3 minutes of fireworks climax) Playlist preempts and holds `events` uninterrupted through `00:00:00` and the 3-minute fireworks climax. Added `tests/test_playlist_and_scroll_boundaries.py` (105 tests pass); gateway firmware remains v2.8.2.
- **v0.17.14** — fixed both Events freezes on the real AC6951C panel (`00:08:54` continuous countdown freeze and the fireworks freeze 1–2 s after `00:00:00`): on AC6951C any flash write (`CMD_SEND_FILE`, including background `POST /stage`) immediately stops the active hardware GIF decoder, so Events no longer uses `POST /stage` or sends any BLE upload while an animated GIF (`title_gif`, scrolling `days_gif`, `celebrate_gif`) is playing. Next-screen media is pre-rendered in server RAM only (`_event_media_cache`), `<24 h` countdowns (both N-second rotation screens and the 0–120 min continuous window) tick via tiny 1 Hz `64×16` PNGs (`POST /image`, ~400 B across 4 rotating slots, never showing `00:00:00`), static `days_gif` screens RLE-merge consecutive identical frames in `_pack_timed_gif` (~430–540 B, 2 frames instead of ~18 KB), `build_event_celebrate_media` produces a compact infinite-loop GIF (<12 KB) sent once at `00:00:00` with zero BLE traffic during single-event celebration and the 3-minute climax window, and `POST /gif` / `GatewayPanelClient.show_gif` switch slots cleanly without blocking the ESP32 v2.8.2 gateway on `opExpect`. Updated AC6951C hardware-modeled tests (`tests/test_event_transitions.py`, `tests/test_event_continuous.py`, `tests/test_event_segment_boundary.py`; 100 tests pass); gateway firmware remains v2.8.2.
- **v0.17.13** — fixed the continuous Events countdown freezing at the 60-second segment boundary on the real AC6951C panel: the panel only reloads a GIF on a mode change and ignores a GIF→GIF `SHOW_GIF`, so every `image → gif` segment now primes its first frame as a tiny PNG (`prime` in `POST /stage`; older bridges get the first-frame PNG staged by the app), the bridge never reuses the active or reserved/pending panel slot, and `POST /show` waits for the A1 panel ACK and returns `{primed, acked}` while the app repeats `/show`, falls back to direct `/image` + `/gif`, calibrates retry timing and resets retry state per segment. Added `tests/test_event_segment_boundary.py` and extended `tests/test_event_transitions.py` (128 tests total); gateway firmware remains v2.8.2.
- **v0.17.12** — added the **Continuous countdown, min before event** (`Непрерывный отсчёт, мин до события`) setting: **0–120 min** (default **10**, `countdown_lead_min` in `events.json`, old files migrate to 10, `0` disables). When the nearest upcoming event is within the window (`0 < seconds_left <= N * 60`), Events locks onto it and shows a non-stop `icon + HH:MM:SS` countdown without switching to other events, titles or day screens until the exact target; long countdowns are split into chained 60-second local GIF segments ≤25.5 KB with prefetch and staged `/stage` upload of the next segment and a tiny `/show` switch at the boundary, so seconds never pause, skip or repeat, and fireworks start exactly at `00:00:00`. Added `tests/test_event_continuous.py` and extended `tests/test_event_transitions.py` (119 tests total); gateway firmware remains v2.8.2.
- **v0.17.11** — fixed the Events countdown freezing at the end: the live `<24 h` countdown is now a single pre-rendered GIF with one `HH:MM:SS` frame per second (1000 ms per frame, 200 ms anti-wrap hold tail instead of the old 3 s/12 s tails), and the next screen is prefetched and uploaded into the panel's inactive flash slot via the embedded bridge `POST /stage`, then switched at the exact boundary with a tiny `POST /show` command (`POST /image` and `/gif` still work in direct mode). Added look-ahead prefetching, screen trimming to the event target/24 h boundary and suppression of the `00:00:00` frame so fireworks take over exactly at the target. Changed `app/extras.py`, `app/main.py`, `bridge/bridge.py`, `bridge/README.md` and `tests/test_event_transitions.py`; all 110 unit tests pass; gateway firmware remains v2.8.2.
- **v0.17.10** — fixed the first Events countdown after a long scrolling title and synced `<html lang>` with the saved UI language: the BLE lead before the first countdown frame is now calibrated for the actual PNG upload latency (the first-frame PNG fallback runs on the initial title upload too, and on any first GIF upload), so at 0.1/0.3/0.5/1.0 s BLE latency the first countdown frame lands on the title boundary with 0.000 s delay and countdown ticks stay exactly 1.0 s apart; `web/i18n.js` applies the saved language to `<html lang>` on initial load/reload, not only after a manual EN/RU switch. Expanded `tests/test_event_transitions.py` (99 tests total); gateway firmware remains v2.8.2.
- **v0.17.9** — fixed Events localization and icon/text centring: `ru`, `ru-RU` and `ru_RU` now all render Russian day forms (e.g. `7 дней` for Christmas instead of English `7 days`), and `/api/lang` invalidates the prefetched Events cache by language and epoch so switching EN/RU never serves stale-language media. The event icon cell is `x=0..13`, the text box is `x=15..62` with a blank column at `x=14` and a matching right margin at `x=63`, and `EVENT_TEXT_Y=1` optically centres the text against the icon while keeping the 16 px face, full scrolling for long terms and 1/1 margins on `7 дней` / `7 days`. Added `tests/test_event_localization_layout.py` (97 tests total); gateway firmware remains v2.8.2.
- **v0.17.8** — redesigned the Events section to the approved preview: the **Screen interval, s** setting (5–60 s, default 8 s, EN/RU) governs every screen; long titles scroll until completely gone; a strict finite state machine `title → count/days → next event` prevents early switching; the live `HH:MM:SS` countdown runs for exactly N seconds; background prefetch/cache and measured BLE upload lead make transitions seamless; starting Events as a Playlist step resets the FSM to the title. Expanded `tests/test_event_days.py` and `tests/test_event_transitions.py` (85 tests total); gateway firmware remains v2.8.2.
- **v0.17.7** — the live Events `HH:MM:SS` countdown now renders in the compact 14 px `TerminusPixel16-Bold` strike with 1 px tracking, so `17:23:48` fits the 48 px term box with a blank column between digits and colons (no sticking); every panel text surface was audited for spacing. Horizontal scrolling is kept only for Text, Events, Reminders and Smart Home notifications; Clocks, Timer, Presets/Pomodoro, Home Sensors, Finance, Weather, Astronomy, Ecology, Alarms/Splash stay static and use compact strikes (16/14/12/10/8 px) of the same canonical face or the static 5×6 Astro/Eco telemetry when a line is wider than 64 px. Expanded `tests/test_event_days.py` and `tests/test_scroll_fixed_font.py` (74 tests total); gateway firmware remains v2.8.2.
- **v0.17.6** — removed the 2-second pause at the boundary of the live Events countdown: the next event's media is prefetched in the background while the current event is on screen, the ready first frame is sent early using the measured BLE upload lead-time, and the runtime switches atomically on `count_done`; the `last_attempt` pause no longer delays a new event key, and stale uploads are discarded when the Events state changes. Expanded `tests/test_event_transitions.py` with regression tests for short PNG titles, long scrolling GIFs, days GIFs with 100–500 ms BLE delay, prefetch caching and the real `/api/events` + `/api/events/preview` flow (68 tests total); gateway firmware remains v2.8.2.
- **v0.17.5** — weather returns to the compact static `TerminusPixel16-Bold` strikes from v0.17.3 (14 px current temperature, 12 px daily max/min) with centred text and no horizontal scrolling; extreme two-digit ranges drop degree signs to fit instead of scrolling. Astronomy day-length and daily-delta telemetry labels are compact 5×6 forms that always fit without scrolling (`5ч58м` / `5h58m`, `+3м` / `+3m`, `+45с` / `+45s`, `24ч00м` / `24h00m`), including polar day/night and a proper minus sign; all other sections keep the fixed 16 px face with scrolling. Added regression tests in `tests/test_scroll_fixed_font.py` (63 tests total); gateway firmware remains v2.8.2.
- **v0.17.4** — two-font pixel system: all system text uses the fixed 16 px `TerminusPixel16-Bold` face with horizontal scrolling for long lines (Events terms such as `365 дней` / `1298 дней`, reminders, presets, notifications, weather, finance), while the compact 5×6 bitmap is kept only for the Astronomy and Ecology telemetry lines; Astro/Eco labels are shown in full without abbreviations (full moon phase names, daylight/polar and eco hazard labels scroll when wider than the panel); Astro Russian quarter labels are short numbered forms (`1-я`–`4-я четверть`) with EN/RU i18n. Added `tests/test_scroll_fixed_font.py` (59 tests total); gateway firmware remains v2.8.2.
- **v0.17.3** — unified system pixel text on the canonical `TerminusPixel16-Bold` / `TerminusPixel16-Medium` faces with size-only scaling (clocks, weather, alarms, splash, presets, timers, previews and events; no native-strike or Press Start fallback for small sizes); Events now render title, day term and live countdown in the same configured font and strike, with long terms scrolling instead of changing fonts; all v0.17.2 smooth transition fixes are preserved. Added `tests/test_font_unification.py` (26 tests total: event days, event transitions and font unification); gateway firmware remains v2.8.2.
- **v0.17.2** — fixed abrupt transitions between Events informers on the panel: the days screen holds its last frame while the next GIF uploads (no lone-letter loop artifact), the `>=24 h` days screen completes its full cycle before the live `<24 h` per-second countdown, and rotation to a countdown/celebrate event skips the preview GIF. Added `tests/test_event_transitions.py` (17 tests total); gateway firmware remains v2.8.2.
- **v0.17.1** — Pixels editor now uses the shared 16-color palette picker (same swatches, order, EN/RU labels and keyboard behavior as every other color control); Events show the title first, then icon and remaining term in the web UI and on the panel, with correct RU/EN day pluralization (1 день / 2 дня / 5 дней / 21 день, 1 day / 2 days).
- **v0.17.0** — unified 16-color Pixels palette picker for every color control in the web UI (Text, Clocks, Timer, Events, Reminders, Smart Home notifications and Home Sensors), 4×4 grid, EN/RU, mobile-friendly, legacy custom colors preserved.
- **v0.16.2** — Smart Home sensors deletion fix (saved empty list stays empty; rotation stops).
- **v0.16.1** — EN/RU switching fixes for server previews, presets, sensors, events and playlist labels.
- **v0.16.0** — configurable Weather & Astronomy screen interval in seconds.

All releases and gateway firmware builds: [GitHub Releases](https://github.com/flipperrok/kLed/releases).

---

## Privacy

The public repository contains **no Wi‑Fi credentials, tokens or personal domains**. `secrets.h` is git-ignored; the public firmware build (`firmware/build_web_firmware.sh`) excludes `secrets.h`, scrubs host paths from binaries with `-ffile-prefix-map` and ships only generic factory images.

## License

[MIT](LICENSE)

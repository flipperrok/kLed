# kLed

[![Release](https://img.shields.io/github/v/release/flipperrok/kLed?color=0071e3)](https://github.com/flipperrok/kLed/releases)
[![License](https://img.shields.io/badge/license-MIT-30d158.svg)](LICENSE)
[![Gateway firmware](https://img.shields.io/badge/gateway%20firmware-v2.8.1-ff9f0a.svg)](firmware/kled_gateway)
[![Docker Hub](https://img.shields.io/docker/v/flipperrok/kled?label=docker%20hub&color=0a84ff)](https://hub.docker.com/r/flipperrok/kled)

Самодостаточная веб‑панель управления и прошивка **ESP32 BLE‑шлюза** для гибких светодиодных матриц **PixelJoy** (`64×16`, чип `AC6951C`, проверено на `P0AE_E721`, прошивка `1.8.9`).

Проект не требует перепрошивки самой LED‑матрицы: вся графика, шрифты, анимации, часы, погода, астрономия и расписания рендерятся по штатному BLE‑протоколу панели.

![Режимы панели kLed](docs/images/panel-modes.png)

```
Браузер / PWA  ──►  Docker-контейнер kLed (:8088, встроенный мост)  ──►  HTTP LAN  ──►  ESP32 BLE-шлюз (:80)  ──►  BLE  ──►  Панель 64×16
                                                                     └─►  (или локальный BLE на хосте Mac / Linux без ESP32)
```

> **Язык:** интерфейс по умолчанию **английский**; русский включается только после выбора **RU** в переключателе `EN / RU` в правом верхнем углу. Выбор запоминается в браузере (`localStorage`), сохраняется на сервере и синхронизируется с ESP32‑шлюзом (e‑paper / OLED / Captive Portal и подписи на панели). English README: [README.md](README.md).

---

## Быстрый старт (Docker)

Мост для работы с ESP32‑шлюзом **уже встроен внутрь контейнера** (`BLE_BRIDGE_URL=embedded`) — запускать отдельные скрипты на хосте не нужно.

**Готовый образ из Docker Hub** (`linux/amd64` + `linux/arm64`, публичный — вход не нужен):

```bash
docker pull flipperrok/kled:latest        # или зафиксировать релиз: flipperrok/kled:v0.14.0
docker run -d --name kled --restart unless-stopped \
  -p 8088:8080 \
  -e BLE_BRIDGE_URL=embedded -e DATA_DIR=/data \
  --add-host=host.docker.internal:host-gateway \
  -v "$PWD/data:/data" \
  flipperrok/kled:latest
```

**Или сборка из исходников через Docker Compose:**

```bash
git clone https://github.com/flipperrok/kLed.git
cd kLed
docker compose up -d --build
```

Если репозиторий уже склонирован и хочется использовать готовый образ, а не собирать локально: `docker compose pull && docker compose up -d` (в compose указан `flipperrok/kled:latest`, можно переопределить через `KLED_IMAGE=...`).

Откройте **<http://localhost:8088>** (внешний порт задаётся переменной `KLED_PORT`, по умолчанию `8088`).
Все пользовательские настройки, коллекция пиксель‑арта, события, будильники, плейлист, MQTT и адрес шлюза сохраняются в `./data` (`/data` внутри контейнера).

> Перед подключением закройте мобильное приложение PixelJoy на телефоне: матрица держит только одно активное BLE‑соединение. Кнопка **Disconnect** в шапке веб‑интерфейса корректно освобождает панель обратно для телефона.

---

## Скриншоты

| Сцены (18 бесшовных анимаций) | Часы (6 пиксельных стилей) |
|---|---|
| ![Сцены](docs/images/web-ui-scenes.png) | ![Часы](docs/images/web-ui-clock.png) |

| Погода (Open‑Meteo) | Астрономия и световой день (офлайн NOAA, Луна 12×12) |
|---|---|
| ![Погода](docs/images/web-ui-weather.png) | ![Астрономия](docs/images/web-ui-astro.png) |

| Экология, УФ и Kp | Пресеты и Помодоро |
|---|---|
| ![Экология](docs/images/web-ui-eco.png) | ![Пресеты](docs/images/web-ui-presets.png) |

| Умный дом, MQTT и датчики | Настройки, шлюз и прошивка по USB |
|---|---|
| ![Умный дом](docs/images/web-ui-smart-home.png) | ![Настройки](docs/images/web-ui-settings.png) |

| События и обратные отсчёты | Текст и эффекты |
|---|---|
| ![События](docs/images/web-ui-events.png) | ![Текст](docs/images/web-ui-text.png) |

### Примеры живых экранов панели

| Погода | Астрономия | Экология | Рассвет будильника |
|---|---|---|---|
| ![Погода](docs/images/panel-weather.gif) | ![Астрономия](docs/images/panel-astro.gif) | ![Экология](docs/images/panel-eco.gif) | ![Будильник](docs/images/panel-alarm.gif) |

### Русский интерфейс (только после выбора RU)

<img src="docs/images/web-ui-russian.png" alt="Русский интерфейс после выбора RU" width="640">

---

## ESP32 BLE‑шлюз (`firmware/kled_gateway`)

Плата ESP32 ставится рядом с панелью, подключается к домашнему **Wi‑Fi 2.4 ГГц** и держит быстрое постоянное BLE‑соединение с матрицей. Экраны шлюза по умолчанию английские и переключаются на русский только вместе с языком kLed.

### Поддерживаемые платы (с дисплеем и без)

Готовые профили в `firmware/kled_gateway/platformio.ini`. На платах без экрана код дисплея полностью отключается на этапе компиляции и не трогает GPIO/SPI/I2C‑пины:

| Профиль PlatformIO (`-e`) | Плата | Дисплей | Особенности |
|---|---|---|---|
| `lilygo-t3s3-epaper` *(алиас `tlora-t3s3`)* | **LilyGo T3S3 V1 E‑Paper** (`ESP32-S3`, 4 МБ Flash, PSRAM) | Встроенный **E‑Paper 2.13"** (`DEPG0213BN`) | Двухкарточный дашборд: IP, статус kLed, имя панели, сигналы Wi‑Fi и BLE в дБм, статус авто‑будильника |
| `esp32-headless` | **Классическая ESP32** (`ESP32-WROOM-32`, `DevKitC`, `NodeMCU-32S`) | Без дисплея | Универсальная сборка без PSRAM |
| `esp32s3-headless` | **ESP32‑S3** (`DevKitC-1`, `SuperMini`) | Без дисплея | USB‑CDC, без PSRAM |
| `esp32c3-headless` | **ESP32‑C3** (`SuperMini`, `DevKitM-1`) | Без дисплея | Компактные одноядерные RISC‑V |
| `esp32-oled` | **Классическая ESP32 + I2C OLED 0.96" / 1.3"** (`SSD1306`, `128×64`, `0x3C`) | I2C OLED `128×64` | Проверка шины I2C при старте: без экрана работает как headless |

> Все профили используют разметку `min_spiffs.csv` с двумя OTA‑слотами. Для `esp32-oled` пины I2C можно задать через `build_flags` (`-DOLED_SDA_PIN=21 -DOLED_SCL_PIN=22`), статусный светодиод — через `-DKLED_STATUS_LED_PIN=2`.

### Первая прошивка по USB (2 способа)

1. **В 1 клик из браузера (`Web Serial`, без Python и PlatformIO):**
   - Откройте онлайн‑прошивальщик **<https://flipperrok.github.io/kLed/>** или вкладку **Настройки → Прошивка ESP32 по USB из браузера** (Chrome / Edge / Brave / Opera).
   - Подключите плату USB‑кабелем, выберите модель и нажмите **Flash over USB** — браузер запишет чистый заводской образ `v2.8.1` по адресу `0x0`.
   - Сразу после прошивки **Improv Wi‑Fi Serial** покажет сети 2.4 ГГц: введите пароль, и плата сама передаст свой IP в настройки kLed.

   ![Web Serial прошивальщик](docs/images/web-flasher.png)

2. **Сборка из исходников через PlatformIO:**
   ```bash
   cd firmware
   python3 -m venv .venv
   ./.venv/bin/pip install platformio

   cd kled_gateway
   ../.venv/bin/pio run -e esp32-headless
   ../.venv/bin/pio run -e esp32-headless -t upload
   ```
   Для пересборки всех 5 чистых публичных образов (`web/firmware/*.factory.bin.gz`, без `secrets.h` и путей хоста) запустите `./firmware/build_web_firmware.sh`.

### Настройка Wi‑Fi (3 способа)

> ESP32 / ESP32‑S3 / ESP32‑C3 поддерживают **только 2.4 ГГц**.

0. **По USB из браузера (`Improv Wi‑Fi Serial`):** кнопка **Configure Wi‑Fi over USB** в Настройках.
1. **Через встроенную точку доступа (Captive Portal):**
   - При первом включении (или если роутер недоступен 20 секунд) шлюз поднимает открытую сеть **`kLed-Gateway-XXXX`**.
   - Подключитесь к ней — откроется страница **`http://192.168.4.1`** со списком сетей 2.4 ГГц и полем пароля (по умолчанию на английском).
   - Нажмите **Save & connect**: настройки сохранятся в NVS, шлюз подключится к роутеру и покажет полученный IP (также доступен `http://kled-gateway.local`).
   - Сменить Wi‑Fi позже: `http://<IP-шлюза>/wifi`.
2. **Опционально при сборке (`secrets.h`):** скопируйте `include/secrets.example.h` в `include/secrets.h` (файл в `.gitignore`).

### Подключение в веб‑интерфейсе и OTA

1. **Настройки → Шлюз BLE (ESP32)** → введите IP шлюза (или `kled-gateway.local`) → **Save**.
2. **Find panel** → выберите матрицу PixelJoy → **Connect** (шлюз запомнит панель в NVS).
3. Обновления по воздуху: кнопка **OTA .bin** в карточке шлюза или `curl -F "firmware=@firmware.bin" http://<IP-шлюза>/ota`.

### Автономные будильники и ночной режим

kLed синхронизирует расписание будильников, ночное окно и часовой пояс в NVS ESP32 (`op=sync_alarms`), время плата сверяет по NTP. Даже если сервер выключен, шлюз сам гасит панель на ночь, плавно зажигает рассвет к будильнику и показывает часы `ЧЧ:ММ`.

---

## Прямое подключение по Bluetooth без ESP32 (опционально)

```bash
cd bridge
./run.sh   # локальный BLE-мост на 127.0.0.1:8765 (Linux + Docker: BRIDGE_HOST=0.0.0.0 ./run.sh)
```

В `docker-compose.yml` укажите `BLE_BRIDGE_URL: http://host.docker.internal:8765` и выберите транспорт **Local BLE** в Настройках.

---

## Возможности (`kLed v0.14.0` · шлюз `v2.8.1`)

- **Двуязычный интерфейс (английский основной)** — переключатель `EN / RU` в шапке, выбор запоминается в `localStorage` и на сервере; русский показывается только после явного выбора. Язык синхронизируется со шлюзом ESP32 (`set_lang`), поэтому e‑paper/OLED, Captive Portal и подписи на панели (день недели, астрономия, экология, события, статусы) по умолчанию английские.
- **Единый 1‑битный рендер шрифтов (`app/fonts.py`)** — 5 шрифтов без серого сглаживания: *Pixel* (`Terminus Pixel Bold`), *Pixel Thin* (`Terminus Pixel Medium`), *Arcade* (`Press Start 2P`), *Bold* (`DejaVu Sans Bold`), *Regular* (`DejaVu Sans`).
- **Текст** — до 600 символов, авто‑режим (центр / бегущая строка), радуга, «По кругу / 1 раз», 10 эффектов.
- **Часы** — 6 стилей: *Minimal*, *With seconds*, *Day of week*, *Seconds + day*, *Analog*, *Day progress*.
- **Погода** — Open‑Meteo (90+ городов и поиск по миру), экраны текущей температуры и макс/мин с анимированной иконкой.
- **Астрономия и световой день** — офлайн‑расчёт NOAA по координатам города: восход/закат, длина дня с прибавкой и пиксельная Луна `12×12`.
- **Экология, УФ и Kp (`app/eco.py`)** — `EAQI`/`PM2.5`, УФ‑индекс и индекс `Kp` с 9‑сегментной шкалой бурь (`G1–G5`).
- **Home Assistant / MQTT Auto‑Discovery, вебхуки и датчики дома (`app/ha_mqtt.py`)** — встроенный MQTT‑клиент, `POST /api/notify`, до 4 карточек датчиков.
- **Прошивка ESP32 в 1 клик из браузера (`Web Serial` + `Improv Wi‑Fi Serial`)** — чистые образы `v2.8.1` для всех 5 профилей.
- **События** — обратные отсчёты с иконками `14×14` и ежегодным повтором, живой таймер `ЧЧ:ММ:СС`, салют на 24 часа.
- **Пиксели и коллекция**, **Плейлист**, **18 бесшовных сцен**, **Пресеты и Помодоро**, **Таймер**, **Напоминания**, **Финансы**, **Будильник / Рассвет**.
- **Резервная копия в 1 клик** (`Настройки → Backup`) — экспорт/импорт всех данных одним `.json`‑файлом.
- **PWA для смартфона** — установка на домашний экран iOS / Android при работе через HTTPS.

---

## Приватность

В публичном репозитории **нет Wi‑Fi‑паролей, токенов и личных доменов**. `secrets.h` в `.gitignore`; скрипт публичной сборки прошивки исключает `secrets.h`, вычищает пути хоста через `-ffile-prefix-map` и собирает только универсальные заводские образы.

## Лицензия

[MIT](LICENSE)

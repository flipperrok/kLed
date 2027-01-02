/*
 * kLed ESP32 BLE gateway v2.7 — Universal ESP32 / ESP32-S3 / ESP32-C3 (headless, OLED, or E-Paper)
 *
 * Architecture:
 * 1) LAN HTTP server (:80, `/status`, `/rpc`, `/ota`, `/wifi`) + mDNS (`kled-gateway.local`).
 * 2) Built-in Wi-Fi Access Point & Captive Portal (`kLed-Gateway-XXXX`, http://192.168.4.1)
 *    when Wi-Fi is not configured yet or unreachable (optional compile-time `secrets.h`).
 * 3) Optional display drivers (disabled cleanly on headless boards so no GPIO/SPI/I2C pins are touched):
 *    - `KLED_DISPLAY_EINK_T3S3`: LilyGo T3S3 2.13" E-Paper (`DEPG0213BN`)
 *    - `KLED_DISPLAY_OLED_SSD1306`: 0.96"/1.3" I2C OLED 128x64 (`0x3C`, auto-probed)
 *    - `KLED_DISPLAY_NONE`: headless (any ESP32 / ESP32-S3 / ESP32-C3)
 * 4) Autonomous Night-Off & Sunrise Alarm fallback (NVS + NTP) whenever kLed web is offline.
 */
#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <Update.h>
#include <ArduinoJson.h>
#include <BLEDevice.h>
#include <BLEClient.h>
#include <BLEScan.h>
#include <BLEAdvertisedDevice.h>
#if defined(CONFIG_BLUEDROID_ENABLED)
#include <esp_gap_ble_api.h>
#endif
#if defined(CONFIG_BT_NIMBLE_ENABLED) && defined(CONFIG_BT_NIMBLE_LL_CFG_FEAT_LE_2M_PHY)
#include <host/ble_gap.h>
#endif
#include <mbedtls/base64.h>
#include <mbedtls/sha256.h>
#include <time.h>
#include <math.h>
#include <algorithm>
#include <deque>
#include <map>
#include <vector>

#if !defined(KLED_CLEAN_PUBLIC_BUILD) && __has_include("secrets.h")
#include "secrets.h"
#endif
#ifndef WIFI_SSID
#define WIFI_SSID ""
#endif
#ifndef WIFI_PASS
#define WIFI_PASS ""
#endif

#if defined(KLED_DISPLAY_EINK_T3S3)
#include <SPI.h>
#include <GxEPD2_BW.h>
#include "epd_terminus_fonts.h"
#define KLED_HAS_DISPLAY 1
#define KLED_DISPLAY_NAME "epaper"
#ifndef EDP_CS_PIN
#define EDP_CS_PIN 15
#endif
#ifndef EDP_DC_PIN
#define EDP_DC_PIN 16
#endif
#ifndef EDP_RSET_PIN
#define EDP_RSET_PIN 47
#endif
#ifndef EDP_BUSY_PIN
#define EDP_BUSY_PIN 48
#endif
#ifndef EDP_CLK_PIN
#define EDP_CLK_PIN 14
#endif
#ifndef EDP_MOSI_PIN
#define EDP_MOSI_PIN 11
#endif
#elif defined(KLED_DISPLAY_OLED_SSD1306)
#include <Wire.h>
#include <U8g2lib.h>
#define KLED_HAS_DISPLAY 1
#define KLED_DISPLAY_NAME "oled"
#ifndef OLED_SDA_PIN
#define OLED_SDA_PIN -1
#endif
#ifndef OLED_SCL_PIN
#define OLED_SCL_PIN -1
#endif
#ifndef OLED_I2C_ADDR
#define OLED_I2C_ADDR 0x3C
#endif
#else
#ifndef KLED_DISPLAY_NONE
#define KLED_DISPLAY_NONE 1
#endif
#define KLED_HAS_DISPLAY 0
#define KLED_DISPLAY_NAME "none"
#endif

#ifndef KLED_STATUS_LED_PIN
#define KLED_STATUS_LED_PIN -1
#endif

// Pin background display refresh to Core 0 at idle priority so E-Paper / OLED drawing
// never competes with Arduino's loopTask (WebServer + BLE upload loop) on Core 1.
#define KLED_BG_TASK_CORE 0
#define KLED_BG_TASK_PRIO 0

#define FW_VERSION "2.9.0"
#define BLE_CMD_SHAKE_FIRST 0x00
#define BLE_CMD_SHAKE_SECOND 0x01
#define BLE_CMD_SEND_TIME 0x01
#define BLE_CMD_SEND_FILE 0x07
#define BLE_CMD_DELETE_FILE 0x08
#define BLE_CMD_SHOW_IMG 0x0B
#define BLE_CMD_SHOW_GIF 0x0C
#define BLE_CMD_READ_PROPERTY 0x10
#define BLE_CMD_SWITCH_LIGHT 0x11
#define BLE_CMD_SEND_BRIGHTNESS 0x13
#define BLE_CMD_SET_FLIP 0x15
#define BLE_CMD_SET_MULTI_PACK_V2 0x45

// ---------------------------------------------------------------- globals ---

WebServer server(80);
DNSServer dnsServer;
Preferences prefs;

static String g_wifiSsid;
static String g_wifiPass;
static bool g_wifiFromNvs = false;
static String g_uiLang = "en";
static bool g_apActive = false;
static String g_apSsid;
static uint32_t g_apStopAtMs = 0;
static uint32_t g_wifiLostSinceMs = 0;
static bool g_mdnsStarted = false;

#if defined(KLED_DISPLAY_EINK_T3S3)
GxEPD2_BW<GxEPD2_213_BN, GxEPD2_213_BN::HEIGHT> epd(GxEPD2_213_BN(EDP_CS_PIN, EDP_DC_PIN, EDP_RSET_PIN, EDP_BUSY_PIN));
bool epdOk = false;
#elif defined(KLED_DISPLAY_OLED_SSD1306)
U8G2_SSD1306_128X64_NONAME_F_HW_I2C oled(U8G2_R0, U8X8_PIN_NONE);
bool oledOk = false;
#endif

struct EinkSnapshot {
  bool adopted = false;
  bool bleReady = false;
  bool wifi = false;
  bool apMode = false;
  bool autoArmed = false;
  int rssi = 0;
  int bleRssi = 0;
  char ip[24] = {0};
  char apSsid[32] = {0};
  char panel[40] = {0};
  char bleAddr[24] = {0};
  char mac[24] = {0};
  char autoTip[32] = {0};
  char lang[4] = "en";
};
#if KLED_HAS_DISPLAY
static portMUX_TYPE einkMux = portMUX_INITIALIZER_UNLOCKED;
static EinkSnapshot einkShared;
static volatile uint32_t einkSeq = 0;
#endif

String g_out;                 // JSON reply of the current /rpc call

uint32_t adoptedAtMs = 0;     // last heartbeat/RPC from kLed (0 = never)
uint32_t adoptedCount = 0;
bool g_scanning = false;
String panelName;

BLEClient *bleClient = nullptr;
BLERemoteCharacteristic *writeChar = nullptr;
BLERemoteCharacteristic *notifyChar = nullptr;
bool bleReady = false;
bool bleHandshaken = false;
bool writeNoResponse = false;
uint16_t bleMtu = 23;
String bleAddr;
volatile bool bleLinkLost = false;
volatile bool bleIntentionalClose = false;
static volatile int g_liveBleRssi = 0;
static volatile uint32_t g_liveBleRssiSeq = 0;
static volatile uint32_t g_lastBleActivityMs = 0;
static volatile bool g_showMediaInFlight = false;
static uint8_t g_currentPhyMode = 1;  // 1 = 1M PHY, 2 = 2M PHY

static inline void markBleActivity() {
  g_lastBleActivityMs = millis();
}

uint64_t epochUnixMs = 0;
uint32_t epochSetAt = 0;
bool epochValid = false;
bool ntpStarted = false;

SemaphoreHandle_t notifLock = nullptr;
std::deque<std::vector<uint8_t>> notifIn;  // written by BLE notify callback
std::deque<std::vector<uint8_t>> rxQueue;  // serviced notifications for host ops

struct ScanHit {
  String name;
  int rssi = -999;
  uint8_t addrType = 0;
  std::vector<String> uuids;
};
std::map<String, ScanHit> scanHits;

struct SavedPanelTarget {
  bool autoAllowed = false;
  String addr;
  String name;
  String svcUuid;
  String writeUuid;
  String notifyUuid;
};
static SavedPanelTarget savedPanel;

// --------------------- Autonomous Night-Off & Sunrise Alarm config/state ---

enum AutoAnim : uint8_t {
  ANIM_SUN_DIGITS = 0,
  ANIM_HORIZON = 1,
  ANIM_WAVES = 2,
  ANIM_STARS = 3,
};

struct AutoAlarmItem {
  bool enabled = true;
  uint8_t hour = 7;
  uint8_t minute = 0;
  uint8_t daysMask = 0x7F;   // bit 0 = Mon .. bit 6 = Sun
  uint8_t sunriseMin = 20;
  uint8_t brightness = 70;
  uint8_t anim = ANIM_SUN_DIGITS;
};

struct AutoAlarmConfig {
  bool synced = false;
  bool enabled = false;
  int32_t tzOffsetSec = 10800;   // Europe/Moscow (+03:00)
  uint8_t restoreBright = 35;
  bool flip = false;
  uint8_t clockR = 0, clockG = 255, clockB = 136;
  uint8_t count = 0;
  AutoAlarmItem items[8];
};
static AutoAlarmConfig autoCfg;

// Separate Sleep mode config: controls automatic screen off/on only (independent from alarms).
struct AutoSleepConfig {
  bool synced = false;
  bool enabled = false;
  uint16_t sleepMin = 30;        // 00:30
  uint16_t wakeMin = 420;        // 07:00
  uint8_t daysMask = 0x7F;       // bit 0 = Mon .. bit 6 = Sun (wake-up days)
  uint8_t dimMin = 0;            // gradual dim before bedtime
};
static AutoSleepConfig sleepCfg;

enum AutoModeState : uint8_t {
  AUTO_IDLE = 0,
  AUTO_SLEEP = 1,
  AUTO_SUNRISE = 2,
  AUTO_RING = 3,
  AUTO_CLOCK = 4,
  AUTO_SLEEP_DIM = 5,
};
static AutoModeState autoState = AUTO_IDLE;
static bool autoSleepApplied = false;
static int autoSleepDimLevel = -1;
static int autoActiveIdx = -1;
static uint32_t autoCompletedKey = 0;  // YYYYMMDD * 16 + idx + 1
static int autoLastBright = -1;
static uint32_t autoLastFrameMs = 0;
static int autoLastClockMin = -1;
static uint32_t autoLastBleTryMs = 0;
static uint8_t autoImgIdx = 0;

// TerminusPixel14-Bold 7x10 tabular digits 0..9 (MSB = x=0, bit 0 = x=6)
static const uint8_t kDigits14[10][10] = {
  {0x3E, 0x63, 0x63, 0x67, 0x6F, 0x7B, 0x73, 0x63, 0x63, 0x3E}, // 0
  {0x0C, 0x1C, 0x3C, 0x0C, 0x0C, 0x0C, 0x0C, 0x0C, 0x0C, 0x3F}, // 1
  {0x3E, 0x63, 0x63, 0x03, 0x06, 0x0C, 0x18, 0x30, 0x60, 0x7F}, // 2
  {0x3E, 0x63, 0x63, 0x03, 0x1E, 0x03, 0x03, 0x63, 0x63, 0x3E}, // 3
  {0x03, 0x07, 0x0F, 0x1B, 0x33, 0x63, 0x7F, 0x03, 0x03, 0x03}, // 4
  {0x7F, 0x60, 0x60, 0x60, 0x7E, 0x03, 0x03, 0x03, 0x63, 0x3E}, // 5
  {0x1E, 0x30, 0x60, 0x60, 0x7E, 0x63, 0x63, 0x63, 0x63, 0x3E}, // 6
  {0x7F, 0x03, 0x03, 0x06, 0x06, 0x0C, 0x0C, 0x18, 0x18, 0x18}, // 7
  {0x3E, 0x63, 0x63, 0x63, 0x3E, 0x63, 0x63, 0x63, 0x63, 0x3E}, // 8
  {0x3E, 0x63, 0x63, 0x63, 0x63, 0x3F, 0x03, 0x03, 0x06, 0x3C}, // 9
};

static bool adoptedNow() {
  return adoptedAtMs != 0 && (uint32_t)(millis() - adoptedAtMs) < 20000;
}

static uint64_t utcNowSec() {
  if (epochValid) {
    return (epochUnixMs + (uint64_t)(uint32_t)(millis() - epochSetAt)) / 1000ULL;
  }
  time_t now = time(nullptr);
  if (now > 1700000000) return (uint64_t)now;
  return 0;
}

static bool getLocalTimeNow(struct tm &outTm, int64_t &outLocalSec) {
  uint64_t u = utcNowSec();
  if (u < 1700000000ULL) return false;
  outLocalSec = (int64_t)u + (int64_t)autoCfg.tzOffsetSec;
  time_t t = (time_t)outLocalSec;
  gmtime_r(&t, &outTm);
  return true;
}

static const char *autoStateName() {
  switch (autoState) {
    case AUTO_SLEEP: return "sleep";
    case AUTO_SLEEP_DIM: return "sleep_dim";
    case AUTO_SUNRISE: return "sunrise";
    case AUTO_RING: return "ring";
    case AUTO_CLOCK: return "clock";
    default: return "idle";
  }
}

static uint8_t countActiveAlarms() {
  if (!autoCfg.enabled) return 0;
  uint8_t n = 0;
  for (uint8_t i = 0; i < autoCfg.count; i++) {
    if (autoCfg.items[i].enabled) n++;
  }
  return n;
}

// ------------------------------------------------------------- utilities ---

static uint16_t crc16Modbus(const uint8_t *data, size_t len) {
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < len; i++) {
    crc ^= data[i];
    for (int b = 0; b < 8; b++) crc = (crc & 1) ? (uint16_t)((crc >> 1) ^ 0xA001) : (uint16_t)(crc >> 1);
  }
  return crc;
}

static uint32_t crc32Png(const uint8_t *data, size_t len, uint32_t seed = 0xFFFFFFFFU) {
  uint32_t c = seed;
  for (size_t i = 0; i < len; i++) {
    c ^= data[i];
    for (int k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320U ^ (c >> 1)) : (c >> 1);
  }
  return c;
}

static std::vector<uint8_t> makeFrame(uint8_t cmd, const uint8_t *payload, size_t plen, uint8_t head = 0xA0) {
  std::vector<uint8_t> f;
  f.reserve(plen + 5);
  f.push_back(head);
  f.push_back(cmd);
  f.push_back((uint8_t)(plen + 3));
  if (plen) f.insert(f.end(), payload, payload + plen);
  uint16_t crc = crc16Modbus(f.data(), f.size());
  f.push_back(crc & 0xFF);
  f.push_back(crc >> 8);
  return f;
}

static String b64enc(const uint8_t *data, size_t len) {
  size_t cap = ((len + 2) / 3) * 4 + 8;
  std::vector<uint8_t> out(cap, 0);
  size_t olen = 0;
  if (mbedtls_base64_encode(out.data(), out.size(), &olen, data, len) != 0) return String();
  out[olen] = 0;
  return String((const char *)out.data());
}

static uint8_t *b64decAlloc(const char *s, size_t slen, size_t *outLen) {
  *outLen = 0;
  if (!s || slen == 0) {
    uint8_t *empty = (uint8_t *)ps_malloc(1);
    if (!empty) empty = (uint8_t *)malloc(1);
    return empty;
  }
  size_t cap = (slen / 4 + 1) * 3 + 4;
  uint8_t *buf = (uint8_t *)ps_malloc(cap);
  if (!buf) buf = (uint8_t *)malloc(cap);
  if (!buf) return nullptr;
  size_t olen = 0;
  int rc = mbedtls_base64_decode(buf, cap, &olen, (const unsigned char *)s, slen);
  if (rc != 0) {
    free(buf);
    return nullptr;
  }
  *outLen = olen;
  return buf;
}

static void sendJson(JsonDocument &doc) {
  String s;
  serializeJson(doc, s);
  g_out = s;
}

static void replyOk(int id) {
  JsonDocument d;
  d["id"] = id;
  d["ok"] = true;
  sendJson(d);
}

static void replyError(int id, const char *err, const char *kind = "device") {
  JsonDocument d;
  d["id"] = id;
  d["ok"] = false;
  d["error"] = err;
  d["kind"] = kind;
  sendJson(d);
}

static void sendEventBle(bool connected) {
  (void)connected;
}

static void buildStatus(JsonDocument &d) {
  bool wifiOk = (WiFi.status() == WL_CONNECTED);
  d["fw"] = FW_VERSION;
  d["chip"] = ESP.getChipModel();
  d["display"] = KLED_DISPLAY_NAME;
  d["mac"] = WiFi.macAddress();
  d["ip"] = wifiOk ? WiFi.localIP().toString() : String("");
  d["rssi"] = wifiOk ? WiFi.RSSI() : 0;
  d["wifi_configured"] = (g_wifiSsid.length() > 0);
  if (g_apActive) d["setup_ap"] = g_apSsid;
  d["lang"] = g_uiLang;
  d["adopted"] = adoptedNow();
  d["scanning"] = g_scanning;
  d["ota"] = true;
  JsonObject p = d["panel"].to<JsonObject>();
  p["connected"] = bleReady;
  p["name"] = panelName;
  p["address"] = bleAddr;
  p["mtu"] = bleMtu;
  if (bleReady && g_liveBleRssi < 0) p["rssi"] = (int)g_liveBleRssi;
  JsonObject aa = d["auto_alarm"].to<JsonObject>();
  aa["synced"] = autoCfg.synced;
  aa["enabled"] = autoCfg.enabled;
  aa["active_count"] = countActiveAlarms();
  aa["state"] = autoStateName();
  aa["time_ok"] = (utcNowSec() > 1700000000ULL);
  JsonObject asl = d["auto_sleep"].to<JsonObject>();
  asl["synced"] = sleepCfg.synced;
  asl["enabled"] = sleepCfg.enabled;
  asl["sleep_min"] = sleepCfg.sleepMin;
  asl["wake_min"] = sleepCfg.wakeMin;
  asl["days_mask"] = sleepCfg.daysMask;
  asl["dim_min"] = sleepCfg.dimMin;
  d["heap"] = ESP.getFreeHeap();
  d["psram_free"] = (uint32_t)ESP.getFreePsram();
  d["psram_size"] = (uint32_t)ESP.getPsramSize();
  d["fast_media"] = true;
  d["uptime"] = (uint32_t)(millis() / 1000);
}

// ---------------- SHA-256 L1 panel-slot table & L2 PSRAM media cache ---

static void sha256Hex(const uint8_t *data, size_t len, char outHex[65]) {
  uint8_t digest[32];
  mbedtls_sha256(data ? data : (const uint8_t *)"", len, digest, 0);
  static const char kHex[] = "0123456789abcdef";
  for (int i = 0; i < 32; i++) {
    outHex[i * 2] = kHex[(digest[i] >> 4) & 0x0F];
    outHex[i * 2 + 1] = kHex[digest[i] & 0x0F];
  }
  outHex[64] = 0;
}

struct L1PanelSlot {
  char name[16] = {0};
  char sha[65] = {0};
};
static const int kL1MaxSlots = 20;
static L1PanelSlot g_l1Slots[kL1MaxSlots];

static void l1ClearAll() {
  for (int i = 0; i < kL1MaxSlots; i++) {
    g_l1Slots[i].name[0] = 0;
    g_l1Slots[i].sha[0] = 0;
  }
}

static void l1Evict(const char *name) {
  if (!name || !name[0]) return;
  for (int i = 0; i < kL1MaxSlots; i++) {
    if (strcmp(g_l1Slots[i].name, name) == 0) {
      g_l1Slots[i].name[0] = 0;
      g_l1Slots[i].sha[0] = 0;
    }
  }
}

static bool l1Matches(const char *name, const char *shaHex) {
  if (!name || !name[0] || !shaHex || strlen(shaHex) != 64) return false;
  for (int i = 0; i < kL1MaxSlots; i++) {
    if (strcmp(g_l1Slots[i].name, name) == 0) {
      return strcasecmp(g_l1Slots[i].sha, shaHex) == 0;
    }
  }
  return false;
}

static void l1Record(const char *name, const char *shaHex) {
  if (!name || !name[0] || !shaHex || strlen(shaHex) != 64) return;
  int emptyIdx = -1;
  for (int i = 0; i < kL1MaxSlots; i++) {
    if (strcmp(g_l1Slots[i].name, name) == 0) {
      strlcpy(g_l1Slots[i].sha, shaHex, sizeof(g_l1Slots[i].sha));
      return;
    }
    if (emptyIdx < 0 && g_l1Slots[i].name[0] == 0) emptyIdx = i;
  }
  int slot = (emptyIdx >= 0) ? emptyIdx : 0;
  strlcpy(g_l1Slots[slot].name, name, sizeof(g_l1Slots[slot].name));
  strlcpy(g_l1Slots[slot].sha, shaHex, sizeof(g_l1Slots[slot].sha));
}

struct L2MediaEntry {
  bool used = false;
  char sha[65] = {0};
  uint8_t *data = nullptr;
  size_t len = 0;
  uint32_t lru = 0;
};
static const int kL2MaxEntries = 28;
static const size_t kL2MaxTotalBytes = 640 * 1024;
static L2MediaEntry g_l2Cache[kL2MaxEntries];
static size_t g_l2TotalBytes = 0;
static uint32_t g_l2Clock = 0;

static void l2ClearAll() {
  for (int i = 0; i < kL2MaxEntries; i++) {
    if (g_l2Cache[i].data) {
      free(g_l2Cache[i].data);
      g_l2Cache[i].data = nullptr;
    }
    g_l2Cache[i].used = false;
    g_l2Cache[i].sha[0] = 0;
    g_l2Cache[i].len = 0;
    g_l2Cache[i].lru = 0;
  }
  g_l2TotalBytes = 0;
}

static const L2MediaEntry *l2Find(const char *shaHex) {
  if (!shaHex || strlen(shaHex) != 64) return nullptr;
  for (int i = 0; i < kL2MaxEntries; i++) {
    if (g_l2Cache[i].used && g_l2Cache[i].data && strcasecmp(g_l2Cache[i].sha, shaHex) == 0) {
      g_l2Cache[i].lru = ++g_l2Clock;
      return &g_l2Cache[i];
    }
  }
  return nullptr;
}

static void l2Store(const char *shaHex, const uint8_t *bytes, size_t len) {
  if (!psramFound() || !shaHex || strlen(shaHex) != 64 || !bytes || len == 0 || len > 32768) return;
  for (int i = 0; i < kL2MaxEntries; i++) {
    if (g_l2Cache[i].used && strcasecmp(g_l2Cache[i].sha, shaHex) == 0) {
      g_l2Cache[i].lru = ++g_l2Clock;
      return;
    }
  }
  auto countUsed = []() {
    int c = 0;
    for (int i = 0; i < kL2MaxEntries; i++) if (g_l2Cache[i].used) c++;
    return c;
  };
  while ((g_l2TotalBytes + len > kL2MaxTotalBytes || countUsed() >= kL2MaxEntries || ESP.getFreePsram() < len + 196608U) && countUsed() > 0) {
    int victim = -1;
    uint32_t bestLru = 0xFFFFFFFFU;
    for (int i = 0; i < kL2MaxEntries; i++) {
      if (g_l2Cache[i].used && g_l2Cache[i].lru <= bestLru) {
        bestLru = g_l2Cache[i].lru;
        victim = i;
      }
    }
    if (victim < 0) break;
    if (g_l2Cache[victim].data) free(g_l2Cache[victim].data);
    g_l2TotalBytes = (g_l2TotalBytes >= g_l2Cache[victim].len) ? (g_l2TotalBytes - g_l2Cache[victim].len) : 0;
    g_l2Cache[victim].data = nullptr;
    g_l2Cache[victim].used = false;
    g_l2Cache[victim].sha[0] = 0;
    g_l2Cache[victim].len = 0;
  }
  if (ESP.getFreePsram() < len + 131072U) return;
  uint8_t *buf = (uint8_t *)ps_malloc(len);
  if (!buf) return;  // strictly PSRAM only; never consume internal DRAM for L2 cache
  int slot = -1;
  for (int i = 0; i < kL2MaxEntries; i++) {
    if (!g_l2Cache[i].used) {
      slot = i;
      break;
    }
  }
  if (slot < 0) {
    free(buf);
    return;
  }
  memcpy(buf, bytes, len);
  g_l2Cache[slot].used = true;
  strlcpy(g_l2Cache[slot].sha, shaHex, sizeof(g_l2Cache[slot].sha));
  g_l2Cache[slot].data = buf;
  g_l2Cache[slot].len = len;
  g_l2Cache[slot].lru = ++g_l2Clock;
  g_l2TotalBytes += len;
}

// -------------------------------------------------- NVS persistence helpers ---

static uint16_t parseHmMin(const char *s, uint16_t defMin) {
  if (!s) return defMin;
  int h = -1, m = -1;
  if (sscanf(s, "%d:%d", &h, &m) == 2 && h >= 0 && h <= 23 && m >= 0 && m <= 59) {
    return (uint16_t)(h * 60 + m);
  }
  return defMin;
}

static void parseHexColor(const char *s, uint8_t &r, uint8_t &g, uint8_t &b) {
  if (!s) return;
  if (*s == '#') s++;
  if (strlen(s) != 6) return;
  unsigned int rv = 0, gv = 0, bv = 0;
  if (sscanf(s, "%02x%02x%02x", &rv, &gv, &bv) == 3) {
    r = (uint8_t)rv;
    g = (uint8_t)gv;
    b = (uint8_t)bv;
  }
}

static bool applyAlarmsJson(const String &raw, bool saveToNvs) {
  JsonDocument doc;
  if (deserializeJson(doc, raw)) return false;
  autoCfg.synced = true;
  autoCfg.enabled = doc["enabled"] | false;
  if (!doc["tz_offset_s"].isNull()) autoCfg.tzOffsetSec = doc["tz_offset_s"].as<int32_t>();
  int rb = doc["restore_brightness"] | (int)autoCfg.restoreBright;
  autoCfg.restoreBright = (uint8_t)max(1, min(100, rb));
  if (!doc["flip"].isNull()) autoCfg.flip = doc["flip"].as<bool>();
  if (doc["clock_color"].is<const char *>()) {
    parseHexColor(doc["clock_color"].as<const char *>(), autoCfg.clockR, autoCfg.clockG, autoCfg.clockB);
  }
  uint8_t cnt = 0;
  if (doc["alarms"].is<JsonArray>()) {
    for (JsonObject a : doc["alarms"].as<JsonArray>()) {
      if (cnt >= 8) break;
      AutoAlarmItem it;
      it.enabled = a["enabled"] | true;
      uint16_t hm = parseHmMin(a["time"] | "07:00", 420);
      it.hour = (uint8_t)(hm / 60);
      it.minute = (uint8_t)(hm % 60);
      uint8_t mask = 0;
      if (a["days"].is<JsonArray>()) {
        for (JsonVariant dv : a["days"].as<JsonArray>()) {
          int di = dv | -1;
          if (di >= 0 && di <= 6) mask |= (uint8_t)(1U << di);
        }
      }
      it.daysMask = mask ? mask : 0x7F;
      int sm = a["sunrise_min"] | 20;
      it.sunriseMin = (uint8_t)max(1, min(90, sm));
      int br = a["brightness"] | 70;
      it.brightness = (uint8_t)max(1, min(100, br));
      const char *an = a["animation"] | "sun_digits";
      if (strcmp(an, "horizon") == 0) it.anim = ANIM_HORIZON;
      else if (strcmp(an, "waves") == 0) it.anim = ANIM_WAVES;
      else if (strcmp(an, "stars") == 0) it.anim = ANIM_STARS;
      else it.anim = ANIM_SUN_DIGITS;
      autoCfg.items[cnt++] = it;
    }
  }
  autoCfg.count = cnt;
  if (saveToNvs) {
    prefs.begin("kled", false);
    prefs.putString("alarms", raw);
    prefs.end();
  }
  return true;
}

static bool applySleepJson(const String &raw, bool saveToNvs) {
  JsonDocument doc;
  if (deserializeJson(doc, raw)) return false;
  sleepCfg.synced = true;
  sleepCfg.enabled = doc["enabled"] | false;
  sleepCfg.sleepMin = parseHmMin(doc["sleep_at"] | "00:30", 30);
  sleepCfg.wakeMin = parseHmMin(doc["wake_at"] | "07:00", 420);
  uint8_t mask = 0;
  if (doc["days"].is<JsonArray>()) {
    for (JsonVariant dv : doc["days"].as<JsonArray>()) {
      int di = dv | -1;
      if (di >= 0 && di <= 6) mask |= (uint8_t)(1U << di);
    }
  }
  sleepCfg.daysMask = mask;
  int dm = doc["dim_min"] | 0;
  sleepCfg.dimMin = (uint8_t)max(0, min(60, dm));
  if (!doc["tz_offset_s"].isNull()) autoCfg.tzOffsetSec = doc["tz_offset_s"].as<int32_t>();
  int rb = doc["restore_brightness"] | (int)autoCfg.restoreBright;
  autoCfg.restoreBright = (uint8_t)max(1, min(100, rb));
  if (!doc["flip"].isNull()) autoCfg.flip = doc["flip"].as<bool>();
  if (saveToNvs) {
    prefs.begin("kled", false);
    prefs.putString("sleep", raw);
    prefs.end();
  }
  return true;
}

static void savePanelToNvs(bool autoAllowed, const char *addr, const char *nm,
                           const char *svc, const char *wr, const char *nt) {
  savedPanel.autoAllowed = autoAllowed;
  if (addr && addr[0]) savedPanel.addr = String(addr);
  if (nm && nm[0]) savedPanel.name = String(nm);
  if (svc && svc[0]) savedPanel.svcUuid = String(svc);
  if (wr && wr[0]) savedPanel.writeUuid = String(wr);
  if (nt && nt[0]) savedPanel.notifyUuid = String(nt);
  prefs.begin("kled", false);
  prefs.putBool("p_auto", savedPanel.autoAllowed);
  if (savedPanel.addr.length()) prefs.putString("p_addr", savedPanel.addr);
  if (savedPanel.name.length()) prefs.putString("p_name", savedPanel.name);
  if (savedPanel.svcUuid.length()) prefs.putString("p_svc", savedPanel.svcUuid);
  if (savedPanel.writeUuid.length()) prefs.putString("p_wr", savedPanel.writeUuid);
  if (savedPanel.notifyUuid.length()) prefs.putString("p_nt", savedPanel.notifyUuid);
  prefs.end();
}

static bool isConfiguredWifiSsid(const String &s) {
  String t = s;
  t.trim();
  return t.length() > 0 && t != "..." && t != "CHANGE_ME" && t != "YOUR_WIFI_SSID";
}

static void saveWifiToNvs(const String &ssid, const String &pass) {
  prefs.begin("kled", false);
  if (ssid.length() > 0) {
    prefs.putString("w_ssid", ssid);
    prefs.putString("w_pass", pass);
  } else {
    prefs.remove("w_ssid");
    prefs.remove("w_pass");
  }
  prefs.end();
}

static void saveLangToNvs(const String &lang) {
  prefs.begin("kled", false);
  prefs.putString("lang", lang);
  prefs.end();
}

static void loadNvsState() {
  prefs.begin("kled", true);
  savedPanel.autoAllowed = prefs.getBool("p_auto", false);
  savedPanel.addr = prefs.getString("p_addr", "");
  savedPanel.name = prefs.getString("p_name", "");
  savedPanel.svcUuid = prefs.getString("p_svc", "");
  savedPanel.writeUuid = prefs.getString("p_wr", "");
  savedPanel.notifyUuid = prefs.getString("p_nt", "");
  String al = prefs.getString("alarms", "");
  String sl = prefs.getString("sleep", "");
  String nvsSsid = prefs.getString("w_ssid", "");
  String nvsPass = prefs.getString("w_pass", "");
  String nvsLang = prefs.getString("lang", "en");
  prefs.end();
  g_uiLang = (nvsLang == "ru") ? "ru" : "en";
  if (isConfiguredWifiSsid(nvsSsid)) {
    g_wifiSsid = nvsSsid;
    g_wifiPass = nvsPass;
    g_wifiFromNvs = true;
  } else if (isConfiguredWifiSsid(String(WIFI_SSID))) {
    g_wifiSsid = String(WIFI_SSID);
    g_wifiPass = String(WIFI_PASS);
    g_wifiFromNvs = false;
  } else {
    g_wifiSsid = "";
    g_wifiPass = "";
    g_wifiFromNvs = false;
  }
  if (al.length() > 2) {
    applyAlarmsJson(al, false);
  }
  if (sl.length() > 2) {
    applySleepJson(sl, false);
  }
}

// ------------------------------------------------------------ BLE plumbing ---

class KledClientCallbacks : public BLEClientCallbacks {
  void onConnect(BLEClient *c) override { log_i("ble connected"); }
  void onDisconnect(BLEClient *c) override {
    if (!bleIntentionalClose) bleLinkLost = true;
  }
#if defined(CONFIG_NIMBLE_ENABLED)
  bool onConnParamsUpdateRequest(BLEClient *pClient, const ble_gap_upd_params *params) override {
    (void)pClient;
    (void)params;
    return false;
  }
#endif
};

static void onNotify(BLERemoteCharacteristic *c, uint8_t *data, size_t len, bool isNotify) {
  if (!data || len == 0 || len > 600) return;
  if (!notifLock) return;
  if (xSemaphoreTake(notifLock, pdMS_TO_TICKS(150)) == pdTRUE) {
    notifIn.emplace_back(data, data + len);
    xSemaphoreGive(notifLock);
  }
}

static void postTimeFrame() {
  uint64_t ms = utcNowSec() * 1000ULL;
  uint8_t pl[8];
  for (int i = 0; i < 8; i++) pl[i] = (uint8_t)((ms >> (8 * i)) & 0xFF);
  auto f = makeFrame(BLE_CMD_SEND_TIME, pl, sizeof(pl), 0xAA);
  if (bleReady && writeChar) {
    writeChar->writeValue(f.data(), f.size(), !writeNoResponse);
  }
}

static void closeBle(bool notifyHost);

static void serviceBle() {
  if (notifLock) {
    while (true) {
      std::vector<uint8_t> pkt;
      xSemaphoreTake(notifLock, portMAX_DELAY);
      if (notifIn.empty()) {
        xSemaphoreGive(notifLock);
        break;
      }
      pkt = std::move(notifIn.front());
      notifIn.pop_front();
      xSemaphoreGive(notifLock);
      if (!pkt.empty() && pkt[0] == 0xA9) {
        postTimeFrame();
        continue;
      }
      rxQueue.push_back(std::move(pkt));
      if (rxQueue.size() > 64) rxQueue.pop_front();
    }
  }
  if (bleLinkLost && !bleIntentionalClose) {
    log_w("BLE link lost");
    closeBle(true);
  }
}

static void clearBleQueues() {
  if (notifLock) {
    xSemaphoreTake(notifLock, portMAX_DELAY);
    notifIn.clear();
    xSemaphoreGive(notifLock);
  }
  rxQueue.clear();
}

static bool bleWriteData(const uint8_t *data, size_t len) {
  if (!bleReady || !writeChar) return false;
  markBleActivity();
  size_t step = bleMtu > 3 ? (size_t)(bleMtu - 3) : 20;
  if (step > 509) step = 509;
  for (size_t i = 0; i < len; i += step) {
    size_t n = min(step, len - i);
    bool ok = false;
    for (int attempt = 0; attempt < 150 && bleReady; attempt++) {
      if (writeChar->writeValue((uint8_t *)(data + i), n, !writeNoResponse)) {
        ok = true;
        break;
      }
      delay(2);
      if ((attempt & 7) == 0) yield();
    }
    if (!ok) return false;
  }
  markBleActivity();
  return true;
}

static void maybeUpdateBlePhy(int rssi) {
#if defined(CONFIG_BT_NIMBLE_ENABLED) && defined(CONFIG_BT_NIMBLE_LL_CFG_FEAT_LE_2M_PHY)
  if (!bleReady || !bleClient || !bleClient->isConnected() || rssi >= 0) return;
  uint16_t connHandle = bleClient->getConnId();
  if (rssi >= -78 && g_currentPhyMode != 2) {
    if (ble_gap_set_prefered_le_phy(
            connHandle,
            BLE_GAP_LE_PHY_2M_MASK | BLE_GAP_LE_PHY_1M_MASK,
            BLE_GAP_LE_PHY_2M_MASK | BLE_GAP_LE_PHY_1M_MASK,
            BLE_GAP_LE_PHY_CODED_ANY) == 0) {
      g_currentPhyMode = 2;
    }
  } else if (rssi <= -82 && g_currentPhyMode != 1) {
    if (ble_gap_set_prefered_le_phy(
            connHandle,
            BLE_GAP_LE_PHY_1M_MASK,
            BLE_GAP_LE_PHY_1M_MASK,
            BLE_GAP_LE_PHY_CODED_ANY) == 0) {
      g_currentPhyMode = 1;
    }
  }
#else
  (void)rssi;
#endif
}

#if defined(CONFIG_BLUEDROID_ENABLED)
static void onBleGapEvent(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param) {
  if (event == ESP_GAP_BLE_READ_RSSI_COMPLETE_EVT && param &&
      param->read_rssi_cmpl.status == ESP_BT_STATUS_SUCCESS &&
      param->read_rssi_cmpl.rssi < 0) {
    g_liveBleRssi = (int)param->read_rssi_cmpl.rssi;
    g_liveBleRssiSeq = g_liveBleRssiSeq + 1;
  }
}
#endif

static void requestBleRssiSample() {
  if (!bleReady || !bleClient || !bleClient->isConnected()) return;
#if defined(CONFIG_BLUEDROID_ENABLED)
  esp_bd_addr_t nativeAddr;
  memcpy(nativeAddr, bleClient->getPeerAddress().getNative(), sizeof(esp_bd_addr_t));
  ::esp_ble_gap_read_rssi(nativeAddr);
#else
  int r = bleClient->getRssi();
  if (r < 0) {
    g_liveBleRssi = r;
    g_liveBleRssiSeq = g_liveBleRssiSeq + 1;
    maybeUpdateBlePhy(r);
  }
#endif
}

static void closeBle(bool notifyHost) {
  bleIntentionalClose = true;
  bleReady = false;
  bleHandshaken = false;
  g_liveBleRssi = 0;
  g_currentPhyMode = 1;
  l1ClearAll();
  if (bleClient) {
    if (bleClient->isConnected()) bleClient->disconnect();
    delay(60);
    delete bleClient;
    bleClient = nullptr;
  }
  writeChar = nullptr;
  notifyChar = nullptr;
  clearBleQueues();
  bleLinkLost = false;
  bleIntentionalClose = false;
  if (notifyHost) sendEventBle(false);
  log_i("ble closed, heap=%u", ESP.getFreeHeap());
}

static bool waitNotif(uint32_t timeoutMs, std::vector<uint8_t> &out, bool *linkLost = nullptr) {
  uint32_t start = millis();
  while ((uint32_t)(millis() - start) <= timeoutMs) {
    serviceBle();
    if (!rxQueue.empty()) {
      out = std::move(rxQueue.front());
      rxQueue.pop_front();
      return true;
    }
    if (bleLinkLost || !bleReady) {
      serviceBle();
      if (!rxQueue.empty()) {
        out = std::move(rxQueue.front());
        rxQueue.pop_front();
        return true;
      }
      if (linkLost) *linkLost = true;
      return false;
    }
    delay(4);
  }
  serviceBle();
  if (!rxQueue.empty()) {
    out = std::move(rxQueue.front());
    rxQueue.pop_front();
    return true;
  }
  return false;
}

static bool waitCmdReply(uint8_t wantCmd, uint32_t timeoutMs, std::vector<uint8_t> &outPkt) {
  uint32_t start = millis();
  while ((uint32_t)(millis() - start) < timeoutMs && bleReady) {
    std::vector<uint8_t> pkt;
    uint32_t rem = timeoutMs - (uint32_t)(millis() - start);
    if (!waitNotif(rem, pkt)) return false;
    if (pkt.size() >= 5 && pkt[0] == 0xA1 && pkt[1] == wantCmd) {
      outPkt = std::move(pkt);
      return true;
    }
  }
  return false;
}

// --------------------------------------------------------------- op: scan ---

class KledScanCallbacks : public BLEAdvertisedDeviceCallbacks {
  void onResult(BLEAdvertisedDevice dev) override {
    if (!dev.haveName()) return;
    String nm = String(dev.getName().c_str());
    nm.trim();
    if (nm.length() == 0) return;
    String ad = String(dev.getAddress().toString().c_str());
    ad.toLowerCase();
    if (!notifLock) return;
    if (xSemaphoreTake(notifLock, pdMS_TO_TICKS(200)) != pdTRUE) return;
    auto it = scanHits.find(ad);
    if (it == scanHits.end() || it->second.rssi < dev.getRSSI()) {
      ScanHit hit;
      hit.name = nm;
      hit.rssi = dev.getRSSI();
      hit.addrType = dev.getAddressType();
      if (dev.haveServiceUUID()) {
        int n = dev.getServiceUUIDCount();
        for (int i = 0; i < n; i++) {
          String u = String(dev.getServiceUUID(i).toString().c_str());
          u.toLowerCase();
          if (u.length()) hit.uuids.push_back(u);
        }
      }
      scanHits[ad] = hit;
    }
    xSemaphoreGive(notifLock);
  }
};

static volatile bool g_scanDone = false;
static void scanDoneCb(BLEScanResults results) {
  (void)results;
  g_scanDone = true;
}

static void opScan(int id, uint32_t timeoutMs) {
  if (bleReady) {
    replyError(id, "busy: BLE is already connected", "busy");
    return;
  }
  if (timeoutMs < 1000) timeoutMs = 1000;
  if (timeoutMs > 10000) timeoutMs = 10000;
  xSemaphoreTake(notifLock, portMAX_DELAY);
  scanHits.clear();
  xSemaphoreGive(notifLock);

  BLEScan *scan = BLEDevice::getScan();
  static KledScanCallbacks *scanCb = new KledScanCallbacks();
  scan->setAdvertisedDeviceCallbacks(scanCb, false, true);
  scan->setActiveScan(true);
  scan->setInterval(60);
  scan->setWindow(59);
  int secs = (int)((timeoutMs + 999) / 1000);
  if (secs < 1) secs = 1;
  g_scanning = true;
  g_scanDone = false;
  bool started = scan->start((uint32_t)secs, scanDoneCb, false);
  if (!started) {
    g_scanning = false;
    replyError(id, "BLE scan could not start (busy)", "busy");
    return;
  }
  uint32_t scanStart = millis();
  uint32_t scanLimit = (uint32_t)secs * 1000 + 3000;
  while (!g_scanDone && (uint32_t)(millis() - scanStart) < scanLimit) {
    delay(10);
  }
  if (!g_scanDone) {
    scan->stop();
    delay(80);
  }
  scan->clearResults();
  g_scanning = false;

  JsonDocument res;
  res["id"] = id;
  res["ok"] = true;
  JsonArray arr = res["devices"].to<JsonArray>();
  xSemaphoreTake(notifLock, portMAX_DELAY);
  for (auto &kv : scanHits) {
    JsonObject o = arr.add<JsonObject>();
    o["name"] = kv.second.name;
    o["address"] = kv.first;
    o["rssi"] = kv.second.rssi;
    o["addr_type"] = kv.second.addrType;
    JsonArray uu = o["uuids"].to<JsonArray>();
    for (auto &u : kv.second.uuids) uu.add(u);
  }
  xSemaphoreGive(notifLock);
  sendJson(res);
}

// ------------------------------------------------------------ op: connect ---

static bool connectBleRaw(const char *addrStr, const char *svcUuid, const char *writeUuid,
                          const char *notifyUuid, uint32_t timeoutMs, const char **errOut) {
  if (bleReady || bleClient) closeBle(false);
  if (!addrStr || !addrStr[0] || !svcUuid || !svcUuid[0] || !writeUuid || !writeUuid[0] || !notifyUuid || !notifyUuid[0]) {
    if (errOut) *errOut = "missing uuid parameters";
    return false;
  }
  String a = String(addrStr);
  a.toLowerCase();
  uint8_t hitType = 0;
  bool haveHit = false;
  xSemaphoreTake(notifLock, portMAX_DELAY);
  auto it = scanHits.find(a);
  if (it != scanHits.end()) {
    hitType = it->second.addrType;
    haveHit = true;
  }
  xSemaphoreGive(notifLock);
  if (timeoutMs < 3000) timeoutMs = 3000;
  if (timeoutMs > 15000) timeoutMs = 15000;

  std::vector<uint8_t> types;
  if (haveHit) types.push_back(hitType);
  if (std::find(types.begin(), types.end(), (uint8_t)0) == types.end()) types.push_back(0);
  if (std::find(types.begin(), types.end(), (uint8_t)1) == types.end()) types.push_back(1);

  bool connected = false;
  for (uint8_t t : types) {
    bleClient = BLEDevice::createClient();
    bleClient->setClientCallbacks(new KledClientCallbacks());
    BLEDevice::setMTU(512);
    BLEAddress addr(a, t);
    if (bleClient->connect(addr, t, timeoutMs / max((size_t)1, types.size()) + 1000)) {
      connected = true;
      break;
    }
    bleIntentionalClose = true;
    delete bleClient;
    bleClient = nullptr;
    bleIntentionalClose = false;
    delay(150);
  }
  if (!connected) {
    if (errOut) *errOut = "BLE connect failed";
    return false;
  }
  bleClient->updateConnParams(6, 10, 0, 1200);
  BLERemoteService *svc = bleClient->getService(svcUuid);
  if (!svc) {
    if (errOut) *errOut = "service not found";
    closeBle(false);
    return false;
  }
  bleMtu = bleClient->getMTU();
  if (bleMtu < 23) bleMtu = 23;
  writeChar = svc->getCharacteristic(writeUuid);
  notifyChar = svc->getCharacteristic(notifyUuid);
  if (!writeChar || !notifyChar) {
    if (errOut) *errOut = "characteristic not found";
    closeBle(false);
    return false;
  }
  writeNoResponse = writeChar->canWriteNoResponse();
  notifyChar->registerForNotify(onNotify, true, true);
  clearBleQueues();
  l1ClearAll();
  g_currentPhyMode = 1;
  bleLinkLost = false;
  bleReady = true;
  bleHandshaken = false;
  bleAddr = a;
  markBleActivity();
  requestBleRssiSample();
  sendEventBle(true);
  return true;
}

static void opConnect(int id, const char *addrStr, const char *svcUuid, const char *writeUuid,
                      const char *notifyUuid, uint32_t timeoutMs) {
  const char *err = "BLE connect failed";
  if (!connectBleRaw(addrStr, svcUuid, writeUuid, notifyUuid, timeoutMs, &err)) {
    replyError(id, err, strcmp(err, "missing uuid parameters") == 0 ? "device" : "ble");
    return;
  }
  savePanelToNvs(true, bleAddr.c_str(), panelName.c_str(), svcUuid, writeUuid, notifyUuid);
  JsonDocument res;
  res["id"] = id;
  res["ok"] = true;
  res["mtu"] = bleMtu;
  res["write_no_response"] = writeNoResponse;
  sendJson(res);
}

// --------------------------------------------------------------- op: write ---

static void opWrite(int id, const char *b64, size_t b64len) {
  if (!bleReady) {
    replyError(id, "panel not connected", "ble");
    return;
  }
  size_t n = 0;
  uint8_t *buf = b64decAlloc(b64, b64len, &n);
  if (!buf) {
    replyError(id, "bad base64", "device");
    return;
  }
  // Notice when kLed completes CCHIP handshake step 2 or deletes a file slot
  if (n >= 5 && buf[0] == 0xA0 && buf[1] == BLE_CMD_SHAKE_SECOND) {
    bleHandshaken = true;
  } else if (n >= 6 && buf[0] == 0xA0 && buf[1] == BLE_CMD_DELETE_FILE) {
    uint8_t nlen = buf[3];
    if (nlen > 0 && nlen < 16 && (size_t)(4 + nlen + 2) <= n) {
      char delName[16] = {0};
      memcpy(delName, buf + 4, nlen);
      delName[nlen] = 0;
      l1Evict(delName);
    }
  }
  bool ok = bleWriteData(buf, n);
  free(buf);
  if (!ok) {
    replyError(id, "BLE write failed", bleReady ? "ble-write" : "ble");
    return;
  }
  replyOk(id);
}

// -------------------------------------------------------------- op: expect ---

static void opExpect(int id, int cmd, JsonArray heads, uint32_t timeoutMs) {
  std::vector<int> want;
  for (JsonVariant v : heads) want.push_back(v.as<int>());
  if (want.empty()) want.push_back(0xA1);
  uint32_t start = millis();
  while (true) {
    serviceBle();
    while (!rxQueue.empty()) {
      auto pkt = std::move(rxQueue.front());
      rxQueue.pop_front();
      if (pkt.size() < 2) continue;
      int h = pkt[0];
      int c = pkt[1];
      bool hOk = std::find(want.begin(), want.end(), h) != want.end();
      if (hOk && (cmd < 0 || c == cmd)) {
        JsonDocument res;
        res["id"] = id;
        res["ok"] = true;
        res["raw"] = b64enc(pkt.data(), pkt.size());
        sendJson(res);
        return;
      }
    }
    if (bleLinkLost || !bleReady) {
      serviceBle();
      if (!rxQueue.empty()) continue;
      replyError(id, "BLE link lost", "ble");
      return;
    }
    if ((uint32_t)(millis() - start) >= timeoutMs) break;
    delay(4);
  }
  replyError(id, "timeout waiting for reply", "timeout");
}

// --------------------------------------------------------------- op: drain ---

static void opDrain(int id, uint32_t timeoutMs) {
  uint32_t start = millis();
  JsonDocument res;
  res["id"] = id;
  JsonArray frames = res["frames"].to<JsonArray>();
  while (true) {
    serviceBle();
    while (!rxQueue.empty()) {
      auto pkt = std::move(rxQueue.front());
      rxQueue.pop_front();
      frames.add(b64enc(pkt.data(), pkt.size()));
    }
    if ((uint32_t)(millis() - start) >= timeoutMs) break;
    delay(4);
  }
  res["ok"] = true;
  sendJson(res);
}

// -------------------------------------------------------------- op: upload ---

static void replyUpload(int id, const std::vector<uint8_t> &payload) {
  JsonDocument res;
  res["id"] = id;
  res["ok"] = true;
  res["payload"] = b64enc(payload.data(), payload.size());
  sendJson(res);
}

// Core file uploader used by HTTP RPC, binary /panel/show_media, L2 PSRAM cache, and autonomous alarm mode.
static bool uploadFileCore(int id, const char *name, uint8_t *data, size_t dlen, uint16_t mtu, bool silent) {
  if (!bleReady) {
    if (!silent) replyError(id, "panel not connected", "ble");
    free(data);
    return false;
  }
  markBleActivity();
  char fileSha[65] = {0};
  sha256Hex(data, dlen, fileSha);
  l2Store(fileSha, data, dlen);
  if (l1Matches(name, fileSha)) {
    free(data);
    std::vector<uint8_t> okPl(1, 1);
    if (!silent) replyUpload(id, okPl);
    return true;
  }
  l1Evict(name);

  size_t nlen = strlen(name);
  size_t plen = 1 + nlen + dlen;
  size_t writeSplit = (size_t)(mtu > 3 ? mtu - 3 : 20);
  if (writeSplit > 509) writeSplit = 509;

  if (plen <= min(writeSplit, (size_t)247)) {
    std::vector<uint8_t> payload;
    payload.reserve(plen);
    payload.push_back((uint8_t)nlen);
    payload.insert(payload.end(), name, name + nlen);
    payload.insert(payload.end(), data, data + dlen);
    free(data);
    auto f = makeFrame(BLE_CMD_SEND_FILE, payload.data(), payload.size());
    if (!bleWriteData(f.data(), f.size())) {
      if (!silent) replyError(id, "BLE write failed", bleReady ? "ble-write" : "ble");
      return false;
    }
    uint32_t start = millis();
    while ((uint32_t)(millis() - start) < 15000) {
      std::vector<uint8_t> r;
      bool lost = false;
      uint32_t remaining = 15000 - (uint32_t)(millis() - start);
      if (!waitNotif(remaining, r, &lost)) {
        if (!silent) replyError(id, lost ? "BLE link lost" : "upload reply timeout", lost ? "ble" : "timeout");
        return false;
      }
      if (r.size() >= 5 && r[0] == 0xA1 && r[1] == BLE_CMD_SEND_FILE) {
        std::vector<uint8_t> pl(r.begin() + 3, r.end() - 2);
        bool ok = !pl.empty() && pl[0] == 1;
        if (ok) l1Record(name, fileSha);
        if (!silent) replyUpload(id, pl);
        return ok;
      }
    }
    if (!silent) replyError(id, "upload reply timeout", "timeout");
    return false;
  }

  // Zero-copy A2 packet assembly directly onto a stack buffer (saves ~43 KB DRAM per 20 KB GIF).
  size_t chunk = writeSplit - 11;
  if (chunk < 8) chunk = 8;
  uint8_t streamHdr[24];
  uint32_t len32 = (uint32_t)plen;
  streamHdr[0] = BLE_CMD_SEND_FILE;
  for (int i = 0; i < 4; i++) streamHdr[1 + i] = (uint8_t)((len32 >> (8 * i)) & 0xFF);
  streamHdr[5] = (uint8_t)nlen;
  size_t hdrPrefixLen = 6 + nlen;
  if (nlen <= sizeof(streamHdr) - 6) {
    memcpy(streamHdr + 6, name, nlen);
  }
  size_t streamSize = 5 + plen;
  size_t total = (streamSize + chunk - 1) / chunk;
  uint16_t session = (uint16_t)(millis() % 500);

  auto fillSlice = [&](size_t off, size_t n, uint8_t *dst) {
    size_t pos = 0;
    while (pos < n) {
      size_t cur = off + pos;
      if (cur < 6) {
        dst[pos++] = streamHdr[cur];
      } else if (cur < hdrPrefixLen) {
        dst[pos++] = (uint8_t)name[cur - 6];
      } else {
        size_t dOff = cur - hdrPrefixLen;
        size_t rem = min(n - pos, dlen - dOff);
        memcpy(dst + pos, data + dOff, rem);
        pos += rem;
      }
    }
  };

  size_t idx = 0;
  bool haveFinal = false;
  std::vector<uint8_t> finalPayload;
  uint32_t start = millis();
  const uint32_t kDeadline = 10000;
  // Adaptive burst window: 6 packets / 20 ms on clean signal, auto-fallback to 4 packets / 30 ms on weak RSSI or A4 resend.
  size_t window = (g_liveBleRssi < 0 && g_liveBleRssi < -82) ? 4 : 6;
  uint32_t burstDelayMs = (window >= 6) ? 20 : 30;
  uint8_t pkt[520];

  auto processPacket = [&](std::vector<uint8_t> &r) {
    if (r.empty()) return;
    if (r[0] == 0xA4 && r.size() >= 12 && r[9] == 1) {
      uint16_t ridx = (uint16_t)r[10] | ((uint16_t)r[11] << 8);
      window = 4;
      burstDelayMs = 30;
      if (ridx > 0 && (size_t)ridx <= total) {
        idx = (size_t)ridx - 1;
      }
    } else if (r[0] == 0xA1 && r.size() >= 5 && r[1] == BLE_CMD_SEND_FILE) {
      finalPayload.assign(r.begin() + 3, r.end() - 2);
      haveFinal = true;
    }
  };

  while (!haveFinal && (uint32_t)(millis() - start) < kDeadline && bleReady) {
    while (idx < total && !haveFinal && (uint32_t)(millis() - start) < kDeadline) {
      size_t end = min(idx + window, total);
      for (size_t j = idx; j < end; j++) {
        size_t off = j * chunk;
        size_t n = min(chunk, streamSize - off);
        pkt[0] = 0xA2;
        pkt[1] = (uint8_t)(session & 0xFF);
        pkt[2] = (uint8_t)(session >> 8);
        pkt[3] = (uint8_t)(total & 0xFF);
        pkt[4] = (uint8_t)((total >> 8) & 0xFF);
        pkt[5] = (uint8_t)((j + 1) & 0xFF);
        pkt[6] = (uint8_t)(((j + 1) >> 8) & 0xFF);
        pkt[7] = (uint8_t)(n & 0xFF);
        pkt[8] = (uint8_t)((n >> 8) & 0xFF);
        fillSlice(off, n, pkt + 9);
        uint16_t crc = crc16Modbus(pkt + 9, n);
        pkt[9 + n] = (uint8_t)(crc & 0xFF);
        pkt[10 + n] = (uint8_t)(crc >> 8);
        if (!bleWriteData(pkt, 11 + n)) {
          free(data);
          if (!silent) replyError(id, "BLE write failed", bleReady ? "ble-write" : "ble");
          return false;
        }
      }
      idx = end;
      if (idx < total) delay(burstDelayMs);
      serviceBle();
      while (!rxQueue.empty() && !haveFinal) {
        auto r = std::move(rxQueue.front());
        rxQueue.pop_front();
        processPacket(r);
      }
    }
    if (haveFinal) break;
    uint32_t wstart = millis();
    while (!haveFinal && bleReady && (uint32_t)(millis() - wstart) < 8000 && (uint32_t)(millis() - start) < kDeadline) {
      serviceBle();
      while (!rxQueue.empty() && !haveFinal) {
        auto r = std::move(rxQueue.front());
        rxQueue.pop_front();
        processPacket(r);
      }
      if (idx < total && !haveFinal) break;
      delay(2);
    }
    if (!bleReady) break;
  }
  free(data);
  markBleActivity();
  if (!haveFinal) {
    if (!silent) {
      bool lost = !bleReady;
      replyError(id, lost ? "BLE link lost" : "upload timeout", lost ? "ble" : "timeout");
    }
    return false;
  }
  bool ok = !finalPayload.empty() && finalPayload[0] == 1;
  if (ok) l1Record(name, fileSha);
  if (!silent) replyUpload(id, finalPayload);
  return ok;
}

static bool opUpload(int id, const char *name, uint8_t *data, size_t dlen, uint16_t mtu, int packV2) {
  (void)packV2;
  return uploadFileCore(id, name, data, dlen, mtu, false);
}

// ------------------------------------------------------------ op: send_cmd ---

static void opSendCmd(int id, int cmd, const char *b64, size_t b64len, uint16_t mtu, int packV2) {
  (void)packV2;
  if (!bleReady) {
    replyError(id, "panel not connected", "ble");
    return;
  }
  size_t plen = 0;
  uint8_t *payload = b64decAlloc(b64, b64len, &plen);
  if (!payload) {
    replyError(id, "bad base64", "device");
    return;
  }
  size_t writeSplit = (size_t)(mtu > 3 ? mtu - 3 : 20);
  if (writeSplit > 247) writeSplit = 247;

  if (plen <= writeSplit) {
    auto f = makeFrame((uint8_t)cmd, payload, plen);
    free(payload);
    if (!bleWriteData(f.data(), f.size())) {
      replyError(id, "BLE write failed", "ble");
      return;
    }
    delay(2);
    serviceBle();
    replyOk(id);
    return;
  }

  size_t chunk = writeSplit - 11;
  if (chunk < 8) chunk = 8;
  std::vector<uint8_t> stream;
  stream.reserve(5 + plen);
  stream.push_back((uint8_t)cmd);
  uint32_t len32 = (uint32_t)plen;
  for (int i = 0; i < 4; i++) stream.push_back((len32 >> (8 * i)) & 0xFF);
  stream.insert(stream.end(), payload, payload + plen);
  free(payload);

  size_t total = (stream.size() + chunk - 1) / chunk;
  uint16_t session = (uint16_t)(millis() % 500);
  size_t idx = 0;
  uint32_t start = millis();
  std::vector<std::vector<uint8_t>> packets;
  packets.reserve(total);
  for (size_t i = 0; i < total; i++) {
    size_t off = i * chunk;
    size_t n = min(chunk, stream.size() - off);
    std::vector<uint8_t> pkt;
    pkt.push_back(0xA2);
    pkt.push_back(session & 0xFF);
    pkt.push_back(session >> 8);
    pkt.push_back(total & 0xFF);
    pkt.push_back((total >> 8) & 0xFF);
    pkt.push_back((i + 1) & 0xFF);
    pkt.push_back(((i + 1) >> 8) & 0xFF);
    pkt.push_back(n & 0xFF);
    pkt.push_back((n >> 8) & 0xFF);
    pkt.insert(pkt.end(), stream.begin() + off, stream.begin() + off + n);
    uint16_t crc = crc16Modbus(stream.data() + off, n);
    pkt.push_back(crc & 0xFF);
    pkt.push_back(crc >> 8);
    packets.push_back(std::move(pkt));
  }
  while (idx < total && (uint32_t)(millis() - start) < 20000 && bleReady) {
    size_t end = min(idx + 4, total);
    for (size_t j = idx; j < end; j++) {
      if (!bleWriteData(packets[j].data(), packets[j].size())) {
        replyError(id, "BLE write failed", "ble");
        return;
      }
    }
    idx = end;
    delay(35);
    serviceBle();
    while (!rxQueue.empty()) {
      auto r = std::move(rxQueue.front());
      rxQueue.pop_front();
      if (!r.empty() && r[0] == 0xA4 && r.size() >= 12 && r[9] == 1) {
        uint16_t ridx = (uint16_t)r[10] | ((uint16_t)r[11] << 8);
        if (ridx > 0 && (size_t)ridx <= total) idx = (size_t)ridx - 1;
      }
    }
  }
  if (!bleReady) {
    replyError(id, "BLE link lost", "ble");
    return;
  }
  delay(40);
  serviceBle();
  replyOk(id);
}

// ------------------------------------------------- chunked upload session ---

struct UploadSession {
  bool active = false;
  char name[64] = {0};
  uint8_t *buf = nullptr;
  size_t total = 0;
  size_t got = 0;
  uint16_t mtu = 23;
  int packV2 = 1;
};
static UploadSession up;

static void uploadReset() {
  if (up.buf) {
    free(up.buf);
    up.buf = nullptr;
  }
  up.active = false;
  up.total = 0;
  up.got = 0;
  up.name[0] = 0;
}

static void opUploadBegin(int id, const char *name, size_t total, uint16_t mtu, int packV2) {
  uploadReset();
  size_t maxAllowed = psramFound() ? (1024 * 1024) : (64 * 1024);
  if (total > maxAllowed) {
    replyError(id, "file too large", "device");
    return;
  }
  up.buf = (uint8_t *)ps_malloc(total > 0 ? total : 1);
  if (!up.buf) up.buf = (uint8_t *)malloc(total > 0 ? total : 1);
  if (!up.buf) {
    replyError(id, "out of memory", "device");
    return;
  }
  strlcpy(up.name, name ? name : "dyn000000", sizeof(up.name));
  up.total = total;
  up.got = 0;
  up.mtu = mtu;
  up.packV2 = packV2;
  up.active = true;
  replyOk(id);
}

static void opUploadChunk(int id, const char *b64, size_t b64len) {
  if (!up.active || !up.buf) {
    replyError(id, "no active upload", "device");
    return;
  }
  if (up.got >= up.total) {
    replyOk(id);
    return;
  }
  size_t olen = 0;
  int rc = mbedtls_base64_decode(up.buf + up.got, up.total - up.got, &olen, (const unsigned char *)b64, b64len);
  if (rc != 0) {
    replyError(id, "bad base64 chunk", "device");
    return;
  }
  up.got += olen;
  JsonDocument res;
  res["id"] = id;
  res["ok"] = true;
  res["got"] = (uint32_t)up.got;
  sendJson(res);
}

static void opUploadEnd(int id) {
  if (!up.active || !up.buf) {
    replyError(id, "no active upload", "device");
    return;
  }
  if (up.got != up.total) {
    replyError(id, "incomplete upload", "device");
    uploadReset();
    return;
  }
  char nm[64];
  strlcpy(nm, up.name, sizeof(nm));
  uint8_t *buf = up.buf;
  size_t len = up.total;
  uint16_t mtu = up.mtu;
  up.buf = nullptr;
  uploadReset();
  opUpload(id, nm, buf, len, mtu, 1);
}

static void opUploadSmall(int id, const char *name, const char *b64, size_t b64len, uint16_t mtu, int packV2,
                          int afterCmd, const char *afterB64, size_t afterB64Len) {
  size_t dlen = 0;
  uint8_t *buf = b64decAlloc(b64, b64len, &dlen);
  if (!buf) {
    replyError(id, "bad base64", "device");
    return;
  }
  bool uploaded = opUpload(id, name, buf, dlen, mtu, packV2);
  if (uploaded && afterCmd >= 0 && afterB64 && afterB64Len > 0 && afterB64Len <= 360) {
    size_t plen = 0;
    uint8_t *pl = b64decAlloc(afterB64, afterB64Len, &plen);
    if (!pl) {
      replyError(id, "bad after_payload", "device");
      return;
    }
    auto f = makeFrame((uint8_t)afterCmd, pl, plen);
    free(pl);
    delay(4);
    bool acked = false;
    for (int attempt = 0; attempt < 2 && !acked && bleReady; attempt++) {
      if (!bleWriteData(f.data(), f.size())) {
        replyError(id, "BLE write failed", bleReady ? "ble-write" : "ble");
        return;
      }
      uint32_t t0 = millis();
      while ((uint32_t)(millis() - t0) < 180 && bleReady) {
        serviceBle();
        while (!rxQueue.empty()) {
          auto pkt = std::move(rxQueue.front());
          rxQueue.pop_front();
          if (pkt.size() >= 4 && pkt[0] == 0xA1 && (int)pkt[1] == afterCmd) {
            acked = true;
            break;
          }
        }
        if (acked) break;
        delay(2);
      }
    }
    JsonDocument res;
    res["id"] = id;
    res["ok"] = true;
    res["payload"] = "AQ==";
    res["shown_ack"] = acked;
    sendJson(res);
  }
}

static size_t buildShowImgPayload(const char *name, uint8_t out[36]) {
  size_t nlen = name ? strlen(name) : 0;
  if (nlen == 0 || nlen > 24) return 0;
  out[0] = 0x01;
  out[1] = (uint8_t)nlen;
  memcpy(out + 2, name, nlen);
  const uint8_t tail[7] = {0x02, 0x01, 0x00, 0x03, 0x02, 0x00, 0x00};
  memcpy(out + 2 + nlen, tail, 7);
  return 2 + nlen + 7;
}

static size_t buildShowGifPayload(const char *name, int speed, uint8_t out[36]) {
  size_t nlen = name ? strlen(name) : 0;
  if (nlen == 0 || nlen > 24) return 0;
  int eff = max(0, 1050 - max(0, min(1050, speed)));
  out[0] = 0x01;
  out[1] = (uint8_t)nlen;
  memcpy(out + 2, name, nlen);
  out[2 + nlen] = 0x03;
  out[3 + nlen] = 0x02;
  out[4 + nlen] = (uint8_t)(eff & 0xFF);
  out[5 + nlen] = (uint8_t)((eff >> 8) & 0xFF);
  return 6 + nlen;
}

static bool sendPanelCmdAcked(uint8_t cmd, const uint8_t *pl, size_t plen, uint32_t waitMs = 160) {
  if (!bleReady || !pl || plen == 0) return false;
  auto f = makeFrame(cmd, pl, plen);
  bool acked = false;
  for (int attempt = 0; attempt < 2 && !acked && bleReady; attempt++) {
    if (!bleWriteData(f.data(), f.size())) return false;
    uint32_t t0 = millis();
    while ((uint32_t)(millis() - t0) < waitMs && bleReady) {
      serviceBle();
      while (!rxQueue.empty()) {
        auto pkt = std::move(rxQueue.front());
        rxQueue.pop_front();
        if (pkt.size() >= 4 && pkt[0] == 0xA1 && pkt[1] == cmd) {
          acked = true;
          break;
        }
      }
      if (acked) break;
      delay(2);
    }
  }
  return acked;
}

static void opShowCached(int id, const char *name, const char *primeName, int speed) {
  if (!bleReady) {
    replyError(id, "panel not connected", "ble");
    return;
  }
  markBleActivity();
  bool primed = false;
  if (primeName && primeName[0]) {
    uint8_t pPl[36];
    size_t pLen = buildShowImgPayload(primeName, pPl);
    if (pLen == 0) {
      replyError(id, "bad prime_name", "device");
      return;
    }
    sendPanelCmdAcked(BLE_CMD_SHOW_IMG, pPl, pLen, 150);
    if (!bleReady) {
      replyError(id, "BLE link lost", "ble");
      return;
    }
    delay(15);
    primed = true;
  }
  uint8_t gPl[36];
  size_t gLen = buildShowGifPayload(name, speed, gPl);
  if (gLen == 0) {
    replyError(id, "bad slot name", "device");
    return;
  }
  bool acked = sendPanelCmdAcked(BLE_CMD_SHOW_GIF, gPl, gLen, 180);
  if (!bleReady) {
    replyError(id, "BLE link lost", "ble");
    return;
  }
  JsonDocument res;
  res["id"] = id;
  res["ok"] = true;
  res["primed"] = primed;
  res["acked"] = acked;
  sendJson(res);
}

static void opShowByHash(int id, const char *name, const char *shaHex, int speed, uint16_t mtu,
                         const char *primeName, const char *primeShaHex) {
  if (!bleReady) {
    replyError(id, "panel not connected", "ble");
    return;
  }
  if (!name || !name[0] || !shaHex || strlen(shaHex) != 64) {
    replyError(id, "bad sha256 parameters", "device");
    return;
  }
  markBleActivity();
  bool needGifUpload = !l1Matches(name, shaHex);
  const L2MediaEntry *gifEntry = nullptr;
  if (needGifUpload) {
    gifEntry = l2Find(shaHex);
    if (!gifEntry) {
      replyError(id, "gif not in PSRAM cache", "cache-miss");
      return;
    }
  }
  bool hasPrime = (primeName && primeName[0]);
  bool needPrimeUpload = hasPrime && primeShaHex && strlen(primeShaHex) == 64 && !l1Matches(primeName, primeShaHex);
  const L2MediaEntry *primeEntry = nullptr;
  if (needPrimeUpload) {
    primeEntry = l2Find(primeShaHex);
    if (!primeEntry) {
      replyError(id, "prime not in PSRAM cache", "cache-miss");
      return;
    }
  }
  if (hasPrime) {
    if (needPrimeUpload && primeEntry) {
      uint8_t *pCopy = (uint8_t *)ps_malloc(primeEntry->len);
      if (!pCopy) pCopy = (uint8_t *)malloc(primeEntry->len);
      if (!pCopy) {
        replyError(id, "out of memory", "device");
        return;
      }
      memcpy(pCopy, primeEntry->data, primeEntry->len);
      if (!uploadFileCore(id, primeName, pCopy, primeEntry->len, mtu, false)) return;
      g_out = "";
    }
    uint8_t pPl[36];
    size_t pLen = buildShowImgPayload(primeName, pPl);
    if (pLen > 0) sendPanelCmdAcked(BLE_CMD_SHOW_IMG, pPl, pLen, 150);
    if (!needGifUpload) delay(15);
  }
  if (needGifUpload && gifEntry) {
    uint8_t *gCopy = (uint8_t *)ps_malloc(gifEntry->len);
    if (!gCopy) gCopy = (uint8_t *)malloc(gifEntry->len);
    if (!gCopy) {
      replyError(id, "out of memory", "device");
      return;
    }
    memcpy(gCopy, gifEntry->data, gifEntry->len);
    if (!uploadFileCore(id, name, gCopy, gifEntry->len, mtu, false)) return;
    g_out = "";
  }
  uint8_t gPl[36];
  size_t gLen = buildShowGifPayload(name, speed, gPl);
  bool acked = (gLen > 0) ? sendPanelCmdAcked(BLE_CMD_SHOW_GIF, gPl, gLen, 180) : false;
  JsonDocument res;
  res["id"] = id;
  res["ok"] = true;
  res["primed"] = hasPrime;
  res["acked"] = acked;
  res["l2_hit"] = true;
  sendJson(res);
}

// ---------------- Autonomous BLE handshake, PNG encoder & Sunrise engine ---

static bool autoHandshakeAndSetup() {
  if (!bleReady) return false;
  if (bleHandshaken) return true;
  clearBleQueues();
  const uint8_t magic[5] = {'C', 'C', 'H', 'I', 'P'};
  std::vector<uint8_t> r1;
  bool gotR1 = false;
  for (int attempt = 0; attempt < 3 && bleReady; attempt++) {
    auto f1 = makeFrame(BLE_CMD_SHAKE_FIRST, magic, 5);
    if (!bleWriteData(f1.data(), f1.size())) return false;
    if (waitCmdReply(BLE_CMD_SHAKE_FIRST, 1200, r1) && r1.size() >= 12) {
      gotR1 = true;
      break;
    }
  }
  if (!gotR1) return false;
  uint8_t s2[7] = {'C', 'C', 'H', 'I', 'P', (uint8_t)(r1[8] ^ 0x24), (uint8_t)(r1[9] ^ 0x4C)};
  auto f2 = makeFrame(BLE_CMD_SHAKE_SECOND, s2, 7);
  if (!bleWriteData(f2.data(), f2.size())) return false;
  std::vector<uint8_t> r2;
  if (!waitCmdReply(BLE_CMD_SHAKE_SECOND, 2500, r2) || r2.size() < 11 || r2[8] != 0) return false;
  bleHandshaken = true;

  // Negotiate multi-pack v2 for fast frame uploads + apply saved vertical flip
  uint8_t one = 1;
  auto fp = makeFrame(BLE_CMD_READ_PROPERTY, &one, 1);
  std::vector<uint8_t> rp;
  if (bleWriteData(fp.data(), fp.size()) && waitCmdReply(BLE_CMD_READ_PROPERTY, 1500, rp) && rp.size() >= 14) {
    uint8_t f1 = rp[11];
    bool supV2 = (f1 >> 2) & 1;
    bool noRespA4 = (f1 >> 5) & 1;
    if (supV2) {
      uint8_t mp[2] = {1, (uint8_t)(noRespA4 ? 200 : 4)};
      auto fmp = makeFrame(BLE_CMD_SET_MULTI_PACK_V2, mp, 2);
      bleWriteData(fmp.data(), fmp.size());
      delay(20);
    }
  }
  uint8_t fl = autoCfg.flip ? 1 : 0;
  auto ffl = makeFrame(BLE_CMD_SET_FLIP, &fl, 1);
  bleWriteData(ffl.data(), ffl.size());
  delay(20);
  serviceBle();
  clearBleQueues();
  return true;
}

static bool ensureAutoBle() {
  if (bleReady && bleHandshaken) return true;
  if (bleReady && !bleHandshaken) return autoHandshakeAndSetup();
  if (!savedPanel.autoAllowed || savedPanel.addr.length() == 0 || savedPanel.svcUuid.length() == 0) return false;
  uint32_t now = millis();
  if (autoLastBleTryMs != 0 && (uint32_t)(now - autoLastBleTryMs) < 15000) return false;
  autoLastBleTryMs = now;
  panelName = savedPanel.name;
  const char *err = nullptr;
  if (!connectBleRaw(savedPanel.addr.c_str(), savedPanel.svcUuid.c_str(),
                     savedPanel.writeUuid.c_str(), savedPanel.notifyUuid.c_str(), 7000, &err)) {
    return false;
  }
  if (!autoHandshakeAndSetup()) {
    closeBle(false);
    return false;
  }
  return true;
}

static bool autoSendPower(bool on) {
  if (!ensureAutoBle()) return false;
  uint8_t pl = on ? 1 : 0;
  auto f = makeFrame(BLE_CMD_SWITCH_LIGHT, &pl, 1);
  bool ok = bleWriteData(f.data(), f.size());
  delay(25);
  serviceBle();
  clearBleQueues();
  return ok;
}

static bool autoSendBrightness(uint8_t level) {
  if (!ensureAutoBle()) return false;
  uint8_t pl = (uint8_t)max(1, min(100, (int)level));
  auto f = makeFrame(BLE_CMD_SEND_BRIGHTNESS, &pl, 1);
  bool ok = bleWriteData(f.data(), f.size());
  delay(25);
  serviceBle();
  clearBleQueues();
  return ok;
}

static void appendPngChunk(std::vector<uint8_t> &out, const char tag[4], const uint8_t *data, size_t len) {
  out.push_back((len >> 24) & 0xFF);
  out.push_back((len >> 16) & 0xFF);
  out.push_back((len >> 8) & 0xFF);
  out.push_back(len & 0xFF);
  size_t tagPos = out.size();
  out.insert(out.end(), (const uint8_t *)tag, (const uint8_t *)tag + 4);
  if (len) out.insert(out.end(), data, data + len);
  uint32_t crc = crc32Png(out.data() + tagPos, 4 + len) ^ 0xFFFFFFFFU;
  out.push_back((crc >> 24) & 0xFF);
  out.push_back((crc >> 16) & 0xFF);
  out.push_back((crc >> 8) & 0xFF);
  out.push_back(crc & 0xFF);
}

// Build a PixelJoy-compatible 64x16 8-bit RGB PNG (filter 0, uncompressed zlib stored block = 3156 B)
static uint8_t *encodeSimplePng64x16(const uint8_t rgb[16][64][3], size_t &outLen) {
  const size_t rawLen = 16 * (1 + 64 * 3);  // 3088 B
  std::vector<uint8_t> idat;
  idat.reserve(2 + 5 + rawLen + 4);
  idat.push_back(0x78);  // zlib CMF
  idat.push_back(0x01);  // zlib FLG (no preset dict, check bits)
  idat.push_back(0x01);  // BFINAL=1, BTYPE=00 (stored)
  idat.push_back(rawLen & 0xFF);
  idat.push_back((rawLen >> 8) & 0xFF);
  uint16_t nlen = (uint16_t)(~rawLen & 0xFFFF);
  idat.push_back(nlen & 0xFF);
  idat.push_back((nlen >> 8) & 0xFF);

  uint32_t s1 = 1, s2 = 0;
  auto pushAdler = [&](uint8_t b) {
    idat.push_back(b);
    s1 += b;
    if (s1 >= 65521U) s1 -= 65521U;
    s2 += s1;
    if (s2 >= 65521U) s2 -= 65521U;
  };
  for (int y = 0; y < 16; y++) {
    pushAdler(0);  // filter 0
    for (int x = 0; x < 64; x++) {
      pushAdler(rgb[y][x][0]);
      pushAdler(rgb[y][x][1]);
      pushAdler(rgb[y][x][2]);
    }
  }
  uint32_t adler = (s2 << 16) | s1;
  idat.push_back((adler >> 24) & 0xFF);
  idat.push_back((adler >> 16) & 0xFF);
  idat.push_back((adler >> 8) & 0xFF);
  idat.push_back(adler & 0xFF);

  std::vector<uint8_t> png;
  png.reserve(3200);
  const uint8_t sig[8] = {0x89, 'P', 'N', 'G', 0x0D, 0x0A, 0x1A, 0x0A};
  png.insert(png.end(), sig, sig + 8);
  const uint8_t ihdr[13] = {0, 0, 0, 64, 0, 0, 0, 16, 8, 2, 0, 0, 0};
  appendPngChunk(png, "IHDR", ihdr, 13);
  appendPngChunk(png, "IDAT", idat.data(), idat.size());
  appendPngChunk(png, "IEND", nullptr, 0);

  uint8_t *buf = (uint8_t *)ps_malloc(png.size());
  if (!buf) buf = (uint8_t *)malloc(png.size());
  if (!buf) {
    outLen = 0;
    return nullptr;
  }
  memcpy(buf, png.data(), png.size());
  outLen = png.size();
  return buf;
}

static bool autoShowRgbFrame(const uint8_t rgb[16][64][3]) {
  if (!ensureAutoBle()) return false;
  size_t pngLen = 0;
  uint8_t *png = encodeSimplePng64x16(rgb, pngLen);
  if (!png || pngLen == 0) return false;
  static const char *kNames[4] = {"img000001", "img000002", "img000003", "img000004"};
  const char *nm = kNames[autoImgIdx & 3];
  autoImgIdx++;
  if (!uploadFileCore(-1, nm, png, pngLen, bleMtu, true)) return false;
  uint8_t showPl[18] = {0x01, 0x09};
  memcpy(showPl + 2, nm, 9);
  const uint8_t tail[7] = {0x02, 0x01, 0x00, 0x03, 0x02, 0x00, 0x00};
  memcpy(showPl + 11, tail, 7);
  auto f = makeFrame(BLE_CMD_SHOW_IMG, showPl, sizeof(showPl));
  delay(4);
  bool ok = bleWriteData(f.data(), f.size());
  uint32_t t0 = millis();
  while ((uint32_t)(millis() - t0) < 120 && bleReady) {
    serviceBle();
    bool ack = false;
    while (!rxQueue.empty()) {
      auto pkt = std::move(rxQueue.front());
      rxQueue.pop_front();
      if (pkt.size() >= 4 && pkt[0] == 0xA1 && pkt[1] == BLE_CMD_SHOW_IMG) ack = true;
    }
    if (ack) break;
    delay(2);
  }
  return ok;
}

static inline uint8_t mixU8(uint8_t a, uint8_t b, float k) {
  if (k <= 0.0f) return a;
  if (k >= 1.0f) return b;
  return (uint8_t)roundf(a + (b - a) * k);
}

static void drawTime14(uint8_t rgb[16][64][3], int hh, int mm, int xStart, int yTop,
                       uint8_t cr, uint8_t cg, uint8_t cb, int colonPad = 2) {
  int digs[4] = {(hh / 10) % 10, hh % 10, (mm / 10) % 10, mm % 10};
  int x = xStart;
  for (int idx = 0; idx < 4; idx++) {
    int d = digs[idx];
    for (int ry = 0; ry < 10; ry++) {
      int dy = yTop + ry;
      if (dy < 0 || dy >= 16) continue;
      uint8_t bits = kDigits14[d][ry];
      for (int rx = 0; rx < 7; rx++) {
        int dx = x + rx;
        if (dx >= 0 && dx < 64 && (bits & (1 << (6 - rx)))) {
          rgb[dy][dx][0] = cr;
          rgb[dy][dx][1] = cg;
          rgb[dy][dx][2] = cb;
        }
      }
    }
    x += 7;
    if (idx == 0 || idx == 2) {
      x += 1;
    } else if (idx == 1) {
      int cx = x + colonPad;
      for (int dy = yTop + 2; dy <= yTop + 3; dy++) {
        for (int dx = cx; dx <= cx + 1; dx++) {
          if (dx >= 0 && dx < 64 && dy >= 0 && dy < 16) {
            rgb[dy][dx][0] = cr; rgb[dy][dx][1] = cg; rgb[dy][dx][2] = cb;
          }
        }
      }
      for (int dy = yTop + 6; dy <= yTop + 7; dy++) {
        for (int dx = cx; dx <= cx + 1; dx++) {
          if (dx >= 0 && dx < 64 && dy >= 0 && dy < 16) {
            rgb[dy][dx][0] = cr; rgb[dy][dx][1] = cg; rgb[dy][dx][2] = cb;
          }
        }
      }
      x += 2 + colonPad * 2;
    }
  }
}

static void renderClockFrame(uint8_t rgb[16][64][3], int hh, int mm) {
  memset(rgb, 0, 16 * 64 * 3);
  // 4*7 + 2 + 2 + 2*3 = 38 px total -> centered at x = (64 - 38)/2 = 13, y = 3
  drawTime14(rgb, hh, mm, 13, 3, autoCfg.clockR, autoCfg.clockG, autoCfg.clockB, 3);
}

static void renderSunriseFrame(uint8_t rgb[16][64][3], uint8_t variant, float p, int alarmH, int alarmM) {
  if (p < 0.0f) p = 0.0f;
  if (p > 1.0f) p = 1.0f;
  memset(rgb, 0, 16 * 64 * 3);

  if (variant == ANIM_HORIZON) {
    for (int y = 0; y < 16; y++) {
      float t = y / 15.0f;
      uint8_t br = mixU8(6, 28, t), bg = mixU8(8, 18, t), bb = mixU8(24, 60, t);
      uint8_t wr = mixU8(120, 255, t), wg = mixU8(28, 170, t), wb = mixU8(80, 60, t);
      float k = max(0.0f, (p - 0.15f) * 1.05f) * powf(t, 1.2f) + (t > 0.75f ? 0.22f * p : 0.0f);
      uint8_t cr = mixU8(br, wr, k), cg = mixU8(bg, wg, k), cb = mixU8(bb, wb, k);
      for (int x = 0; x < 64; x++) {
        rgb[y][x][0] = cr; rgb[y][x][1] = cg; rgb[y][x][2] = cb;
      }
    }
    for (int y = 13; y < 16; y++) {
      for (int x = 0; x < 64; x++) {
        rgb[y][x][0] = (uint8_t)min(255, (int)(rgb[y][x][0] + 120 * p));
        rgb[y][x][1] = (uint8_t)min(255, (int)(rgb[y][x][1] + 70 * p));
        rgb[y][x][2] = (uint8_t)min(255, (int)(rgb[y][x][2] + 20 * p));
      }
    }
    int sy = (int)roundf(17.0f - 10.0f * p);
    int r = p < 0.8f ? 3 : 4;
    float sk = min(1.0f, 0.25f + p);
    for (int y = 0; y < 16; y++) {
      for (int x = 0; x < 64; x++) {
        int dx = x - 32, dy = y - sy;
        if (dx * dx + dy * dy <= r * r) {
          rgb[y][x][0] = mixU8(rgb[y][x][0], 255, sk);
          rgb[y][x][1] = mixU8(rgb[y][x][1], 225, sk);
          rgb[y][x][2] = mixU8(rgb[y][x][2], 120, sk);
        }
      }
    }
    return;
  }

  if (variant == ANIM_WAVES) {
    for (int y = 0; y < 16; y++) {
      float t = y / 15.0f;
      uint8_t nr = mixU8(5, 30, t), ng = mixU8(7, 14, t), nb = mixU8(24, 52, t);
      uint8_t wr = mixU8(120, 255, t), wg = mixU8(40, 150, t), wb = mixU8(90, 70, t);
      float k = max(0.0f, p - 0.12f) * 0.95f * (0.4f + 0.6f * t);
      uint8_t cr = mixU8(nr, wr, k), cg = mixU8(ng, wg, k), cb = mixU8(nb, wb, k);
      for (int x = 0; x < 64; x++) {
        rgb[y][x][0] = cr; rgb[y][x][1] = cg; rgb[y][x][2] = cb;
      }
    }
    float cy = 16.0f - 9.0f * p, cx = 46.0f, r = 2.6f + 1.8f * p;
    float sk = min(1.0f, 0.3f + 0.7f * p);
    for (int y = 0; y < 16; y++) {
      for (int x = 0; x < 64; x++) {
        float dx = x - cx, dy = y - cy;
        if (dx * dx + dy * dy <= r * r) {
          rgb[y][x][0] = mixU8(rgb[y][x][0], 255, sk);
          rgb[y][x][1] = mixU8(rgb[y][x][1], 224, sk);
          rgb[y][x][2] = mixU8(rgb[y][x][2], 120, sk);
        }
      }
    }
    const float bases[3] = {10.0f, 12.0f, 14.0f};
    const float amps[3] = {1.4f, 1.2f, 0.9f};
    const float spds[3] = {0.9f, -1.3f, 1.8f};
    const uint8_t cd[3][3] = {{10, 30, 70}, {14, 24, 58}, {8, 14, 40}};
    const uint8_t cl[3][3] = {{30, 90, 140}, {150, 60, 90}, {255, 140, 60}};
    for (int l = 0; l < 3; l++) {
      for (int x = 0; x < 64; x++) {
        int iy = (int)roundf(bases[l] + amps[l] * sinf(x * 0.28f + p * spds[l] * 6.283185f + l));
        for (int y = max(0, iy); y < 16; y++) {
          float k = min(1.0f, 0.15f + 0.85f * p) * (y == iy ? 1.0f : 0.55f);
          uint8_t wr = mixU8(cd[l][0], cl[l][0], k);
          uint8_t wg = mixU8(cd[l][1], cl[l][1], k);
          uint8_t wb = mixU8(cd[l][2], cl[l][2], k);
          float bk = l < 2 ? 0.78f : 0.6f;
          rgb[y][x][0] = mixU8(rgb[y][x][0], wr, bk);
          rgb[y][x][1] = mixU8(rgb[y][x][1], wg, bk);
          rgb[y][x][2] = mixU8(rgb[y][x][2], wb, bk);
        }
      }
    }
    return;
  }

  if (variant == ANIM_STARS) {
    for (int y = 0; y < 16; y++) {
      float t = y / 15.0f;
      uint8_t nr = mixU8(4, 16, t), ng = mixU8(6, 18, t), nb = mixU8(22, 50, t);
      uint8_t dr = mixU8(40, 255, t), dg = mixU8(20, 120, t), db = mixU8(80, 60, t);
      float k = max(0.0f, (p - 0.25f) / 0.75f) * (0.35f + 0.65f * t);
      uint8_t cr = mixU8(nr, dr, k), cg = mixU8(ng, dg, k), cb = mixU8(nb, db, k);
      for (int x = 0; x < 64; x++) {
        rgb[y][x][0] = cr; rgb[y][x][1] = cg; rgb[y][x][2] = cb;
      }
    }
    if (p < 0.8f) {
      float sk = max(0.0f, 1.0f - p * 1.25f);
      static const uint8_t kStars[12][2] = {
        {4, 2}, {11, 5}, {18, 1}, {25, 6}, {33, 2}, {41, 4},
        {48, 1}, {52, 6}, {8, 8}, {21, 8}, {37, 7}, {15, 3},
      };
      for (int i = 0; i < 12; i++) {
        int sx = kStars[i][0], sy = kStars[i][1];
        rgb[sy][sx][0] = mixU8(rgb[sy][sx][0], 220, sk);
        rgb[sy][sx][1] = mixU8(rgb[sy][sx][1], 230, sk);
        rgb[sy][sx][2] = mixU8(rgb[sy][sx][2], 255, sk);
      }
    }
    if (p > 0.35f) {
      float q = (p - 0.35f) / 0.65f;
      float cy = 17.0f - 9.0f * q, r = 3.0f + 1.2f * q;
      float sk = min(1.0f, 0.3f + 0.7f * q);
      for (int y = 0; y < 16; y++) {
        for (int x = 0; x < 64; x++) {
          float dx = x - 30.0f, dy = y - cy;
          if (dx * dx + dy * dy <= r * r) {
            rgb[y][x][0] = mixU8(rgb[y][x][0], 255, sk);
            rgb[y][x][1] = mixU8(rgb[y][x][1], 225, sk);
            rgb[y][x][2] = mixU8(rgb[y][x][2], 120, sk);
          }
        }
      }
    }
    return;
  }

  // Default: ANIM_SUN_DIGITS — sunrise sky + rising sun on right + crisp HH:MM on left
  for (int y = 0; y < 16; y++) {
    float t = y / 15.0f;
    uint8_t nr = mixU8(6, 26, t), ng = mixU8(7, 16, t), nb = mixU8(22, 54, t);
    uint8_t wr = mixU8(90, 255, t), wg = mixU8(24, 138, t), wb = mixU8(78, 52, t);
    float k = max(0.0f, (p - 0.1f) * 1.05f) * (0.35f + 0.65f * t);
    uint8_t cr = mixU8(nr, wr, k), cg = mixU8(ng, wg, k), cb = mixU8(nb, wb, k);
    for (int x = 0; x < 64; x++) {
      rgb[y][x][0] = cr; rgb[y][x][1] = cg; rgb[y][x][2] = cb;
    }
  }
  int cy = (int)roundf(14.0f - 6.0f * p);
  int cx = 51;
  bool small = (p < 0.30f);
  int r2 = small ? 5 : 10;
  int rim2 = small ? 10 : 17;
  float sk = min(1.0f, 0.42f + 0.58f * p);
  for (int dy = -5; dy <= 5; dy++) {
    int y = cy + dy;
    if (y < 0 || y >= 16) continue;
    for (int dx = -5; dx <= 5; dx++) {
      int x = cx + dx;
      if (x < 0 || x >= 64) continue;
      int d2 = dx * dx + dy * dy;
      if (d2 <= 2) {
        rgb[y][x][0] = mixU8(rgb[y][x][0], 255, sk);
        rgb[y][x][1] = mixU8(rgb[y][x][1], 248, sk);
        rgb[y][x][2] = mixU8(rgb[y][x][2], 196, sk);
      } else if (d2 <= r2) {
        rgb[y][x][0] = mixU8(rgb[y][x][0], 255, sk);
        rgb[y][x][1] = mixU8(rgb[y][x][1], 206, sk);
        rgb[y][x][2] = mixU8(rgb[y][x][2], 68, sk);
      } else if (d2 <= rim2) {
        rgb[y][x][0] = mixU8(rgb[y][x][0], 34, 0.55f * sk);
        rgb[y][x][1] = mixU8(rgb[y][x][1], 16, 0.55f * sk);
        rgb[y][x][2] = mixU8(rgb[y][x][2], 44, 0.55f * sk);
      }
    }
  }
  if (p >= 0.32f) {
    float rk = min(1.0f, (p - 0.32f) / 0.52f);
    float ph = (millis() % 4000U) / 4000.0f * 6.283185f;
    float wc = 0.55f + 0.45f * sinf(ph);
    float wd = 0.55f + 0.45f * sinf(ph + 3.141593f);
    int di = small ? 4 : 5, dout = small ? 5 : 6, dd = small ? 3 : 4;
    const int card[4][2] = {{0, -1}, {0, 1}, {-1, 0}, {1, 0}};
    for (int k = 0; k < 4; k++) {
      int x1 = cx + card[k][0] * di, y1 = cy + card[k][1] * di;
      if (x1 >= 0 && x1 < 64 && y1 >= 0 && y1 < 16) {
        float fk = rk * (0.58f + 0.42f * wc);
        rgb[y1][x1][0] = mixU8(rgb[y1][x1][0], 255, fk);
        rgb[y1][x1][1] = mixU8(rgb[y1][x1][1], 215, fk);
        rgb[y1][x1][2] = mixU8(rgb[y1][x1][2], 95, fk);
      }
      if (p >= 0.55f && wc > 0.36f) {
        int x2 = cx + card[k][0] * dout, y2 = cy + card[k][1] * dout;
        if (x2 >= 0 && x2 < 64 && y2 >= 0 && y2 < 16) {
          float fk2 = rk * wc * 0.85f;
          rgb[y2][x2][0] = mixU8(rgb[y2][x2][0], 255, fk2);
          rgb[y2][x2][1] = mixU8(rgb[y2][x2][1], 215, fk2);
          rgb[y2][x2][2] = mixU8(rgb[y2][x2][2], 95, fk2);
        }
      }
    }
    const int diag[4][2] = {{-1, -1}, {1, -1}, {-1, 1}, {1, 1}};
    for (int k = 0; k < 4; k++) {
      int xd = cx + diag[k][0] * dd, yd = cy + diag[k][1] * dd;
      if (xd >= 0 && xd < 64 && yd >= 0 && yd < 16) {
        float fkd = rk * (0.45f + 0.55f * wd);
        rgb[yd][xd][0] = mixU8(rgb[yd][xd][0], 255, fkd);
        rgb[yd][xd][1] = mixU8(rgb[yd][xd][1], 215, fkd);
        rgb[yd][xd][2] = mixU8(rgb[yd][xd][2], 95, fkd);
      }
    }
  }
  uint8_t tr = mixU8(130, 255, p), tg = mixU8(78, 224, p), tb = mixU8(38, 125, p);
  drawTime14(rgb, alarmH, alarmM, 3, 3, tr, tg, tb, 2);
}

static void autoAlarmTick() {
  static uint32_t lastTickMs = 0;
  uint32_t nowMs = millis();
  if ((uint32_t)(nowMs - lastTickMs) < 1500) return;
  lastTickMs = nowMs;

  if (g_scanning || up.active) return;

  // Whenever kLed web is online, yield completely to kLed.
  if (adoptedNow()) {
    if (autoState != AUTO_IDLE) {
      autoState = AUTO_IDLE;
      autoActiveIdx = -1;
      autoLastBright = -1;
      autoLastClockMin = -1;
    }
    return;
  }

  if (!autoCfg.synced) return;
  struct tm tmNow;
  int64_t localSec = 0;
  if (!getLocalTimeNow(tmNow, localSec)) return;

  int wday = (tmNow.tm_wday + 6) % 7;  // Mon=0 .. Sun=6
  uint32_t ymd = (uint32_t)((tmNow.tm_year + 1900) * 10000 + (tmNow.tm_mon + 1) * 100 + tmNow.tm_mday);
  int secOfDay = tmNow.tm_hour * 3600 + tmNow.tm_min * 60 + tmNow.tm_sec;

  // Alarm-only logic. Alarm sunrise/ring always has priority over Sleep mode.
  if (autoCfg.enabled) {
    for (uint8_t i = 0; i < autoCfg.count; i++) {
      const AutoAlarmItem &a = autoCfg.items[i];
      if (!a.enabled) continue;
      if ((a.daysMask & (1U << wday)) == 0) continue;
      int alarmSec = (int)a.hour * 3600 + (int)a.minute * 60;
      int sunriseSec = max(60, (int)a.sunriseMin * 60);
      int startSec = alarmSec - sunriseSec;
      int ringEndSec = alarmSec + 180;
      uint32_t key = ymd * 16U + (uint32_t)i + 1U;
      if (autoCompletedKey == key) continue;

      if (secOfDay >= startSec && secOfDay < ringEndSec) {
        bool firstEnter = (autoState != AUTO_SUNRISE && autoState != AUTO_RING) || (autoActiveIdx != (int)i);
        autoActiveIdx = (int)i;
        autoState = (secOfDay >= alarmSec) ? AUTO_RING : AUTO_SUNRISE;
        float prog = (secOfDay >= alarmSec) ? 1.0f : ((float)(secOfDay - startSec) / (float)sunriseSec);
        if (prog < 0.0f) prog = 0.0f;
        if (prog > 1.0f) prog = 1.0f;
        int targetBr = max(1, min(100, (int)roundf(1.0f + prog * (float)(a.brightness - 1))));

        if (firstEnter) {
          // Alarm overrides Sleep mode: panel is woken and sunrise owns brightness.
          autoSleepApplied = false;
          autoSleepDimLevel = -1;
          if (!autoSendPower(true)) return;
          autoLastBright = -1;
          autoLastFrameMs = 0;
        }
        if (targetBr != autoLastBright) {
          if (autoSendBrightness((uint8_t)targetBr)) autoLastBright = targetBr;
        }
        if (autoLastFrameMs == 0 || (uint32_t)(nowMs - autoLastFrameMs) >= 5000) {
          static uint8_t frameBuf[16][64][3];
          int dispH = (a.anim == ANIM_SUN_DIGITS) ? tmNow.tm_hour : (int)a.hour;
          int dispM = (a.anim == ANIM_SUN_DIGITS) ? tmNow.tm_min : (int)a.minute;
          renderSunriseFrame(frameBuf, a.anim, prog, dispH, dispM);
          if (autoShowRgbFrame(frameBuf)) {
            autoLastFrameMs = nowMs;
          }
        }
        return;
      }

      // Alarm ring window just finished while we were running it -> transition to offline clock
      if (autoActiveIdx == (int)i && (autoState == AUTO_SUNRISE || autoState == AUTO_RING) && secOfDay >= ringEndSec) {
        autoCompletedKey = key;
        autoActiveIdx = -1;
        autoState = AUTO_CLOCK;
        autoLastClockMin = -1;
        autoSendBrightness(autoCfg.restoreBright);
      }
    }
  }
}

static void autoSleepTick() {
  static uint32_t lastTickMs = 0;
  uint32_t nowMs = millis();
  if ((uint32_t)(nowMs - lastTickMs) < 1500) return;
  lastTickMs = nowMs;

  if (g_scanning || up.active) return;

  if (adoptedNow()) {
    if (autoState == AUTO_SLEEP || autoState == AUTO_SLEEP_DIM) {
      autoState = AUTO_IDLE;
      autoLastClockMin = -1;
    }
    autoSleepApplied = false;
    autoSleepDimLevel = -1;
    return;
  }

  if (!sleepCfg.synced && !autoCfg.synced) return;
  struct tm tmNow;
  int64_t localSec = 0;
  if (!getLocalTimeNow(tmNow, localSec)) return;
  int secOfDay = tmNow.tm_hour * 3600 + tmNow.tm_min * 60 + tmNow.tm_sec;
  int wday = (tmNow.tm_wday + 6) % 7;  // Mon=0 .. Sun=6
  int64_t dayStart = localSec - secOfDay;

  const char *mode = "awake";
  float dimProg = 0.0f;
  if (sleepCfg.synced && sleepCfg.enabled && sleepCfg.daysMask && sleepCfg.sleepMin != sleepCfg.wakeMin) {
    int sleepMin = (int)sleepCfg.sleepMin;
    int wakeMin = (int)sleepCfg.wakeMin;
    int durMin = ((wakeMin - sleepMin) % 1440 + 1440) % 1440;
    if (durMin > 0) {
      for (int k = -1; k <= 2; k++) {
        int64_t wakeDayStart = dayStart + (int64_t)k * 86400LL;
        int wakeWday = ((wday + k) % 7 + 7) % 7;
        if ((sleepCfg.daysMask & (1U << wakeWday)) == 0) continue;
        int64_t wakeAbs = wakeDayStart + (int64_t)wakeMin * 60LL;
        int64_t startAbs = wakeAbs - (int64_t)durMin * 60LL;
        if (localSec >= startAbs && localSec < wakeAbs) {
          mode = "off";
          break;
        }
        if (sleepCfg.dimMin > 0) {
          int64_t dimStart = startAbs - (int64_t)sleepCfg.dimMin * 60LL;
          if (localSec >= dimStart && localSec < startAbs) {
            mode = "dim";
            dimProg = (float)(localSec - dimStart) / (float)((int)sleepCfg.dimMin * 60);
            if (dimProg < 0.0f) dimProg = 0.0f;
            if (dimProg > 1.0f) dimProg = 1.0f;
            break;
          }
        }
      }
    }
  }

  // Alarm sunrise/ring always overrides Sleep mode.
  if (autoState == AUTO_SUNRISE || autoState == AUTO_RING) {
    if (autoSleepApplied || autoSleepDimLevel >= 0) {
      autoSleepApplied = false;
      autoSleepDimLevel = -1;
    }
    return;
  }

  int minOfDay = tmNow.tm_hour * 60 + tmNow.tm_min;
  if (strcmp(mode, "off") == 0) {
    if (!autoSleepApplied || autoState != AUTO_SLEEP) {
      if (autoSendPower(false)) {
        autoSleepApplied = true;
        autoSleepDimLevel = -1;
        autoState = AUTO_SLEEP;
        autoLastClockMin = -1;
      }
    }
    return;
  }

  if (strcmp(mode, "dim") == 0) {
    if (autoSleepApplied) {
      if (!autoSendPower(true)) return;
      autoSleepApplied = false;
    }
    int baseBr = max(1, min(100, (int)autoCfg.restoreBright));
    int target = max(1, min(100, (int)roundf((float)baseBr * (1.0f - dimProg))));
    if (autoSleepDimLevel != target || autoState != AUTO_SLEEP_DIM) {
      if (autoSendBrightness((uint8_t)target)) {
        autoSleepDimLevel = target;
        autoState = AUTO_SLEEP_DIM;
        autoLastClockMin = -1;
      }
    }
    return;
  }

  // Awake: wake panel after sleep and restore saved brightness; keep offline clock up to date.
  if (autoSleepApplied) {
    if (!autoSendPower(true)) return;
    autoSleepApplied = false;
    autoSleepDimLevel = -1;
    autoSendBrightness(autoCfg.restoreBright);
    autoState = AUTO_CLOCK;
    autoLastClockMin = -1;
  } else if (autoSleepDimLevel >= 0) {
    autoSendBrightness(autoCfg.restoreBright);
    autoSleepDimLevel = -1;
    if (autoState == AUTO_SLEEP_DIM) {
      autoState = AUTO_CLOCK;
      autoLastClockMin = -1;
    }
  }
  if (autoState == AUTO_CLOCK && autoLastClockMin != minOfDay) {
    static uint8_t clkBuf[16][64][3];
    renderClockFrame(clkBuf, tmNow.tm_hour, tmNow.tm_min);
    if (autoShowRgbFrame(clkBuf)) {
      autoLastClockMin = minOfDay;
    }
  }
}

// ------------------------------------------------------- command dispatcher ---

static bool extractStringField(String &json, const char *key, String &value) {
  String pat = String("\"") + key + "\"";
  int k = json.indexOf(pat);
  if (k < 0) return false;
  int len = json.length();
  int p = k + pat.length();
  while (p < len && json[p] != ':') p++;
  if (p >= len) return false;
  p++;
  while (p < len && (json[p] == ' ' || json[p] == '\t' || json[p] == '\r' || json[p] == '\n')) p++;
  if (p >= len || json[p] != '"') return false;
  int vstart = p + 1;
  int vend = json.indexOf('"', vstart);
  if (vend < 0) return false;
  value = json.substring(vstart, vend);
  json = json.substring(0, vstart) + json.substring(vend);
  return true;
}

static void handleCommand(String text) {
  if (text.indexOf("\"op\":\"sync_alarms\"") >= 0 || text.indexOf("\"op\": \"sync_alarms\"") >= 0) {
    JsonDocument doc;
    if (deserializeJson(doc, text)) {
      replyError(-1, "bad json", "device");
      return;
    }
    int id = doc["id"] | -1;
    if (!adoptedNow()) adoptedCount++;
    adoptedAtMs = millis();
    if (!applyAlarmsJson(text, true)) {
      replyError(id, "bad alarms payload", "device");
      return;
    }
    JsonDocument res;
    res["id"] = id;
    res["ok"] = true;
    res["active_count"] = countActiveAlarms();
    sendJson(res);
    return;
  }

  if (text.indexOf("\"op\":\"sync_sleep\"") >= 0 || text.indexOf("\"op\": \"sync_sleep\"") >= 0) {
    JsonDocument doc;
    if (deserializeJson(doc, text)) {
      replyError(-1, "bad json", "device");
      return;
    }
    int id = doc["id"] | -1;
    if (!adoptedNow()) adoptedCount++;
    adoptedAtMs = millis();
    if (!applySleepJson(text, true)) {
      replyError(id, "bad sleep payload", "device");
      return;
    }
    JsonDocument res;
    res["id"] = id;
    res["ok"] = true;
    res["enabled"] = sleepCfg.enabled;
    sendJson(res);
    return;
  }

  String data;
  extractStringField(text, "data", data);
  String payloadField;
  if (extractStringField(text, "payload", payloadField) && data.length() == 0) data = payloadField;

  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, text);
  if (err) {
    JsonDocument d;
    d["ok"] = false;
    d["error"] = "bad json";
    d["kind"] = "device";
    sendJson(d);
    return;
  }
  int id = doc["id"] | -1;
  const char *opc = doc["op"].is<const char *>() ? doc["op"].as<const char *>() : "";
  String op = String(opc);
  if (op.length() > 0 && op != "status") {
    if (!adoptedNow()) adoptedCount++;
    adoptedAtMs = millis();
  }

  if (op == "scan") {
    opScan(id, doc["timeout_ms"] | 4000);
  } else if (op == "connect") {
    const char *addr = doc["address"].is<const char *>() ? doc["address"].as<const char *>() : "";
    const char *nm = doc["name"].is<const char *>() ? doc["name"].as<const char *>() : "";
    const char *svcUuid = doc["service_uuid"].is<const char *>() ? doc["service_uuid"].as<const char *>() : "";
    const char *writeUuid = doc["write_uuid"].is<const char *>() ? doc["write_uuid"].as<const char *>() : "";
    const char *notifyUuid = doc["notify_uuid"].is<const char *>() ? doc["notify_uuid"].as<const char *>() : "";
    if (nm && nm[0]) panelName = String(nm);
    opConnect(id, addr, svcUuid, writeUuid, notifyUuid, (uint32_t)(doc["timeout_ms"] | 8000));
  } else if (op == "disconnect") {
    savePanelToNvs(false, nullptr, nullptr, nullptr, nullptr, nullptr);
    closeBle(true);
    panelName = "";
    replyOk(id);
  } else if (op == "status" || op == "heartbeat" || op == "adopt") {
    if (op == "heartbeat" || op == "adopt") {
      if (!adoptedNow()) adoptedCount++;
      adoptedAtMs = millis();
    }
    JsonDocument res;
    buildStatus(res);
    res["id"] = id;
    res["ok"] = true;
    sendJson(res);
  } else if (op == "set_lang") {
    String lg = doc["lang"].is<const char *>() ? String(doc["lang"].as<const char *>()) : String("en");
    lg.trim();
    lg.toLowerCase();
    g_uiLang = (lg == "ru") ? "ru" : "en";
    saveLangToNvs(g_uiLang);
    JsonDocument res;
    res["id"] = id;
    res["ok"] = true;
    res["lang"] = g_uiLang;
    sendJson(res);
  } else if (op == "epoch") {
    epochUnixMs = (uint64_t)(doc["ms"] | 0.0);
    epochSetAt = millis();
    epochValid = true;
    replyOk(id);
  } else if (op == "expect") {
    int cmd = doc["cmd"].isNull() ? -1 : doc["cmd"].as<int>();
    JsonArray heads = doc["heads"].as<JsonArray>();
    opExpect(id, cmd, heads, (uint32_t)(doc["timeout_ms"] | 5000));
  } else if (op == "drain") {
    opDrain(id, (uint32_t)(doc["timeout_ms"] | 1000));
  } else if (op == "write") {
    opWrite(id, data.c_str(), data.length());
  } else if (op == "upload_begin") {
    const char *name = doc["name"].is<const char *>() ? doc["name"].as<const char *>() : "dyn000000";
    opUploadBegin(id, name, (size_t)(doc["total"] | 0), (uint16_t)(doc["mtu"] | 23), doc["pack_v2_num"] | 1);
  } else if (op == "upload_chunk") {
    opUploadChunk(id, data.c_str(), data.length());
  } else if (op == "upload_end") {
    opUploadEnd(id);
  } else if (op == "upload_small") {
    const char *name = doc["name"].is<const char *>() ? doc["name"].as<const char *>() : "dyn000000";
    int afterCmd = doc["after_cmd"].isNull() ? -1 : doc["after_cmd"].as<int>();
    const char *afterPl = doc["after_payload"].is<const char *>() ? doc["after_payload"].as<const char *>() : "";
    opUploadSmall(id, name, data.c_str(), data.length(), (uint16_t)(doc["mtu"] | 23), doc["pack_v2_num"] | 1,
                  afterCmd, afterPl, strlen(afterPl));
  } else if (op == "send_cmd") {
    opSendCmd(id, doc["cmd"] | 0, data.c_str(), data.length(), (uint16_t)(doc["mtu"] | 23), doc["pack_v2_num"] | 1);
  } else if (op == "show_cached") {
    const char *name = doc["name"].is<const char *>() ? doc["name"].as<const char *>() : "";
    const char *primeName = doc["prime_name"].is<const char *>() ? doc["prime_name"].as<const char *>() : "";
    opShowCached(id, name, primeName, doc["speed"] | 600);
  } else if (op == "show_by_hash") {
    const char *name = doc["name"].is<const char *>() ? doc["name"].as<const char *>() : "";
    const char *sha = doc["sha256"].is<const char *>() ? doc["sha256"].as<const char *>() : "";
    const char *primeName = doc["prime_name"].is<const char *>() ? doc["prime_name"].as<const char *>() : "";
    const char *primeSha = doc["prime_sha256"].is<const char *>() ? doc["prime_sha256"].as<const char *>() : "";
    opShowByHash(id, name, sha, doc["speed"] | 600, (uint16_t)(doc["mtu"] | bleMtu), primeName, primeSha);
  } else {
    replyError(id, "unknown op", "device");
  }
}

// ------------------------------------------------ Wi-Fi AP & Captive Portal ---

static String makeApSsid() {
  String mac = WiFi.macAddress();
  String hex;
  for (size_t i = 0; i < mac.length(); i++) {
    char c = mac[i];
    if ((c >= '0' && c <= '9') || (c >= 'A' && c <= 'F') || (c >= 'a' && c <= 'f')) {
      hex += (char)toupper((unsigned char)c);
    }
  }
  String tail = hex.length() >= 4 ? hex.substring(hex.length() - 4) : String("0000");
  return String("kLed-Gateway-") + tail;
}

static void startSetupAp() {
  if (g_apActive) return;
  if (!g_apSsid.length()) g_apSsid = makeApSsid();
  WiFi.mode(WIFI_AP_STA);
  IPAddress apIp(192, 168, 4, 1);
  IPAddress mask(255, 255, 255, 0);
  WiFi.softAPConfig(apIp, apIp, mask);
  WiFi.softAP(g_apSsid.c_str());
  dnsServer.setErrorReplyCode(DNSReplyCode::NoError);
  dnsServer.start(53, "*", apIp);
  g_apActive = true;
  g_apStopAtMs = 0;
  log_i("Setup AP started: %s (http://192.168.4.1)", g_apSsid.c_str());
}

static void stopSetupAp() {
  if (!g_apActive) return;
  dnsServer.stop();
  WiFi.softAPdisconnect(true);
  WiFi.mode(WIFI_STA);
  g_apActive = false;
  g_apStopAtMs = 0;
  log_i("Setup AP stopped");
}

static void startNtpIfReady() {
  if (WiFi.status() == WL_CONNECTED && !ntpStarted) {
    configTime(0, 0, "pool.ntp.org", "time.google.com", "time.cloudflare.com");
    ntpStarted = true;
  }
}

static void startMdnsIfReady() {
  if (WiFi.status() == WL_CONNECTED && !g_mdnsStarted) {
    if (MDNS.begin("kled-gateway")) {
      MDNS.addService("http", "tcp", 80);
      g_mdnsStarted = true;
    }
  }
}

static bool isApClient() {
  if (!g_apActive) return false;
  if (WiFi.status() != WL_CONNECTED) return true;
  return server.client().localIP() == WiFi.softAPIP();
}

static const char kWifiPortalHtml[] PROGMEM = R"KLEDHTML(<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>kLed · Wi-Fi Setup</title>
<style>
:root{color-scheme:dark;--bg:#0b0d12;--card:#141821;--line:#252b39;--txt:#f2f4f8;--sub:#9aa3b5;--acc:#0a84ff;--ok:#30d158;--err:#ff453a}
*{box-sizing:border-box}
body{margin:0;padding:18px;font-family:-apple-system,system-ui,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--txt);display:flex;justify-content:center}
.wrap{width:100%;max-width:420px}
.head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:14px}
.brand{font-size:19px;font-weight:700;letter-spacing:-.01em}
.hright{display:flex;align-items:center;gap:8px}
.ver{font-size:12px;color:var(--sub);font-family:ui-monospace,monospace;background:var(--card);border:1px solid var(--line);padding:3px 8px;border-radius:99px}
.langbtn{font-size:11px;font-weight:700;padding:4px 8px;border-radius:8px;background:var(--card);border:1px solid var(--line);color:var(--sub);cursor:pointer}
.langbtn.on{background:var(--acc);border-color:var(--acc);color:#fff}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin-bottom:12px}
.lbl{display:block;font-size:12px;color:var(--sub);margin-bottom:6px;text-transform:uppercase;letter-spacing:.05em}
input[type=text],input[type=password]{width:100%;padding:11px 12px;border-radius:10px;border:1px solid var(--line);background:#0d1017;color:var(--txt);font-size:15px;outline:none}
input:focus{border-color:var(--acc)}
.field{margin-bottom:12px}
.row{display:flex;gap:8px;align-items:center}
button{cursor:pointer;border:1px solid var(--line);background:#1c2230;color:var(--txt);font-size:14px;font-weight:600;padding:11px 14px;border-radius:10px;transition:.15s}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff;width:100%;font-size:15px}
button:disabled{opacity:.55;cursor:default}
.nets{max-height:220px;overflow-y:auto;display:flex;flex-direction:column;gap:6px;margin-top:8px}
.net{display:flex;justify-content:space-between;align-items:center;padding:9px 11px;border-radius:9px;background:#0f131c;border:1px solid #1e2433;cursor:pointer;text-align:left;width:100%}
.net:hover,.net.sel{border-color:var(--acc);background:#131b2b}
.n-ssid{font-size:14px;font-weight:500;word-break:break-all}
.n-rssi{font-size:12px;color:var(--sub);font-family:ui-monospace,monospace;margin-left:8px;white-space:nowrap}
.msg{padding:11px 12px;border-radius:10px;font-size:13.5px;line-height:1.45;margin-top:12px;display:none}
.msg.ok{display:block;background:rgba(48,209,88,.14);border:1px solid rgba(48,209,88,.4);color:#86f7a2}
.msg.err{display:block;background:rgba(255,69,58,.14);border:1px solid rgba(255,69,58,.4);color:#ff9c96}
.ip{font-family:ui-monospace,monospace;font-size:17px;font-weight:700;color:#fff;display:block;margin:6px 0 2px}
.hint{font-size:12.5px;color:var(--sub);line-height:1.45}
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div class="brand" id="brandTxt">kLed · BLE Gateway</div>
    <div class="hright">
      <button type="button" class="langbtn" id="langEn" onclick="setLang('en')">EN</button>
      <button type="button" class="langbtn" id="langRu" onclick="setLang('ru')">RU</button>
      <span class="ver" id="chipVer">ESP32</span>
    </div>
  </div>
  <div class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:4px">
      <span class="lbl" id="netLbl" style="margin:0">Wi-Fi networks (2.4 GHz)</span>
      <button type="button" id="scanBtn" style="padding:6px 11px;font-size:12.5px">Refresh</button>
    </div>
    <div class="hint" id="curState">Scanning for 2.4 GHz networks…</div>
    <div class="nets" id="netList"></div>
  </div>
  <form class="card" id="wfForm">
    <div class="field">
      <label class="lbl" for="ssid" id="ssidLbl">Network name (SSID · 2.4 GHz only)</label>
      <input id="ssid" type="text" maxlength="32" placeholder="Pick above or type manually" autocomplete="off" required>
    </div>
    <div class="field">
      <label class="lbl" for="pass" id="passLbl">Wi-Fi password</label>
      <div class="row">
        <input id="pass" type="password" maxlength="64" placeholder="Leave empty for an open network" autocomplete="off">
        <button type="button" id="eyeBtn" title="Show password" style="padding:11px 12px">Show</button>
      </div>
    </div>
    <button type="submit" class="pri" id="saveBtn">Save &amp; connect</button>
    <div class="msg" id="msgBox"></div>
  </form>
  <div class="hint" id="footHint" style="text-align:center">ESP32 supports <b>2.4 GHz</b> only. After connecting, note the IP address and enter it in <b>kLed → Settings → BLE Gateway</b>.</div>
</div>
<script>
const $=id=>document.getElementById(id);
let LANG='en';
const TXT={
  en:{brand:'kLed · BLE Gateway',netLbl:'Wi-Fi networks (2.4 GHz)',refresh:'Refresh',scanning:'Scanning for 2.4 GHz networks…',
      ssidLbl:'Network name (SSID · 2.4 GHz only)',ssidPh:'Pick above or type manually',passLbl:'Wi-Fi password',passPh:'Leave empty for an open network',
      show:'Show',hide:'Hide',save:'Save & connect',connecting:'Connecting to ',foot:'ESP32 supports <b>2.4 GHz</b> only. After connecting, note the IP address and enter it in <b>kLed → Settings → BLE Gateway</b>.',
      connectedTo:'Connected to <b>',savedNet:'Saved network “',noLink:'” (no link). Pick a network:',pickNet:'Pick a 2.4 GHz network from the list:',open:' (open)',noNets:'No networks found — click “Refresh” or type the SSID manually.',scanFail:'Could not fetch networks — type the SSID manually.',
      done:'Done! Gateway connected to Wi-Fi.<span class="ip">IP: ',hintIp:'</span>Enter this address in <b>kLed → Settings → BLE Gateway</b> (also available as <code>http://',hintHost:'</code>). The setup access point will turn off shortly.',
      failConn:'Could not connect. Check the password and that the network runs on 2.4 GHz.',savedSwitching:'Settings saved — gateway is switching to your Wi-Fi network. Check its new IP in the router or at kled-gateway.local.',dbm:' dBm'},
  ru:{brand:'kLed · BLE-шлюз',netLbl:'Сети Wi‑Fi (2.4 ГГц)',refresh:'Обновить',scanning:'Сканирую эфир 2.4 ГГц…',
      ssidLbl:'Название сети (SSID · только 2.4 ГГц)',ssidPh:'Выберите выше или введите вручную',passLbl:'Пароль Wi‑Fi',passPh:'Оставьте пустым для открытой сети',
      show:'Показать',hide:'Скрыть',save:'Сохранить и подключить',connecting:'Подключаюсь к ',foot:'ESP32 поддерживает только диапазон <b>2.4 ГГц</b>. После подключения запишите полученный IP‑адрес и укажите его в <b>kLed → Настройки → Шлюз BLE</b>.',
      connectedTo:'Сейчас подключён к <b>',savedNet:'Сохранена сеть «',noLink:'» (нет связи). Выберите сеть:',pickNet:'Выберите сеть 2.4 ГГц из списка:',open:' (открытая)',noNets:'Сети не найдены — нажмите «Обновить» или впишите SSID вручную.',scanFail:'Не удалось получить список сетей — впишите SSID вручную.',
      done:'Готово! Шлюз подключён к Wi‑Fi.<span class="ip">IP: ',hintIp:'</span>Введите этот адрес в <b>kLed → Настройки → Шлюз BLE</b> (также доступен как <code>http://',hintHost:'</code>). Точка доступа сейчас выключится.',
      failConn:'Не удалось подключиться. Проверьте пароль и что выбранная сеть работает на 2.4 ГГц.',savedSwitching:'Настройки сохранены — шлюз переключается в домашнюю сеть Wi‑Fi. Посмотрите его новый IP в роутере или по адресу kled-gateway.local.',dbm:' дБм'}
};
function T(k){return (TXT[LANG]&&TXT[LANG][k])||TXT.en[k]||'';}
function applyLangUI(){
  document.documentElement.lang=LANG;
  $('langEn').className='langbtn'+(LANG==='en'?' on':'');
  $('langRu').className='langbtn'+(LANG==='ru'?' on':'');
  $('brandTxt').textContent=T('brand');
  $('netLbl').textContent=T('netLbl');
  $('scanBtn').textContent=T('refresh');
  $('ssidLbl').textContent=T('ssidLbl');
  $('ssid').placeholder=T('ssidPh');
  $('passLbl').textContent=T('passLbl');
  $('pass').placeholder=T('passPh');
  $('eyeBtn').textContent=$('pass').type==='password'?T('show'):T('hide');
  $('saveBtn').textContent=T('save');
  $('footHint').innerHTML=T('foot');
}
async function setLang(lg){
  LANG=(lg==='ru')?'ru':'en';
  applyLangUI();
  try{await fetch('/wifi/lang',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({lang:LANG})});}catch(e){}
  scan();
}
window.setLang=setLang;
$('eyeBtn').onclick=()=>{const p=$('pass');const s=p.type==='password';p.type=s?'text':'password';$('eyeBtn').textContent=s?T('hide'):T('show');};
async function scan(){
  $('scanBtn').disabled=true;$('curState').textContent=T('scanning');
  try{
    const r=await fetch('/wifi/scan?t='+Date.now());
    const d=await r.json();
    if(d.lang&&d.lang!==LANG){LANG=d.lang==='ru'?'ru':'en';applyLangUI();}
    if(d.chip||d.fw)$('chipVer').textContent=(d.chip||'ESP32')+' · v'+(d.fw||'');
    if(d.connected&&d.ip){
      $('curState').innerHTML=T('connectedTo')+(d.saved_ssid||'')+'</b> · IP: <b>'+d.ip+'</b>';
    }else if(d.saved_ssid){
      $('curState').textContent=T('savedNet')+d.saved_ssid+T('noLink');
      if(!$('ssid').value)$('ssid').value=d.saved_ssid;
    }else{
      $('curState').textContent=T('pickNet');
    }
    const box=$('netList');box.innerHTML='';
    (d.networks||[]).forEach(n=>{
      const b=document.createElement('button');b.type='button';b.className='net';
      const s1=document.createElement('span');s1.className='n-ssid';s1.textContent=n.ssid+(n.open?T('open'):'');
      const s2=document.createElement('span');s2.className='n-rssi';s2.textContent=n.rssi+T('dbm');
      b.appendChild(s1);b.appendChild(s2);
      b.onclick=()=>{document.querySelectorAll('.net').forEach(x=>x.classList.remove('sel'));b.classList.add('sel');$('ssid').value=n.ssid;$('pass').focus();};
      box.appendChild(b);
    });
    if(!(d.networks||[]).length)$('curState').textContent=T('noNets');
  }catch(e){$('curState').textContent=T('scanFail');}
  $('scanBtn').disabled=false;
}
$('scanBtn').onclick=scan;
$('wfForm').onsubmit=async(ev)=>{
  ev.preventDefault();
  const ssid=$('ssid').value.trim(),pass=$('pass').value;
  if(!ssid)return;
  const mb=$('msgBox');mb.className='msg';mb.style.display='none';
  $('saveBtn').disabled=true;$('saveBtn').textContent=T('connecting')+ssid+'…';
  try{
    const r=await fetch('/wifi/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ssid,pass,lang:LANG})});
    const d=await r.json();
    if(d.connected&&d.ip){
      mb.className='msg ok';
      mb.innerHTML=T('done')+d.ip+T('hintIp')+(d.host||'kled-gateway.local')+T('hintHost');
    }else{
      mb.className='msg err';
      mb.textContent=T('failConn');
    }
  }catch(e){
    mb.className='msg ok';
    mb.textContent=T('savedSwitching');
  }
  $('saveBtn').disabled=false;$('saveBtn').textContent=T('save');
};
applyLangUI();
scan();
</script>
</body>
</html>)KLEDHTML";

// -------------------------------------------------------------- HTTP API ---

static void httpSendJson(JsonDocument &d) {
  String s;
  serializeJson(d, s);
  server.send(200, "application/json", s);
}

static void httpStatus() {
  JsonDocument d;
  d["ok"] = true;
  buildStatus(d);
  httpSendJson(d);
}

static void httpWifiPortal() {
  server.sendHeader("Cache-Control", "no-store, no-cache, must-revalidate");
  server.send_P(200, "text/html; charset=utf-8", kWifiPortalHtml);
}

static void httpRoot() {
  if (isApClient()) {
    httpWifiPortal();
    return;
  }
  httpStatus();
}

static void httpCaptiveRedirect() {
  if (isApClient()) {
    server.sendHeader("Location", "http://192.168.4.1/wifi", true);
    server.send(302, "text/plain", "");
    return;
  }
  httpStatus();
}

static void httpWifiScan() {
  struct NetEntry {
    String ssid;
    int rssi;
    bool open;
  };
  std::vector<NetEntry> list;
  int n = WiFi.scanNetworks(false, false);
  for (int i = 0; i < n; i++) {
    String s = WiFi.SSID(i);
    s.trim();
    if (!s.length()) continue;
    int r = WiFi.RSSI(i);
    bool op = (WiFi.encryptionType(i) == WIFI_AUTH_OPEN);
    bool found = false;
    for (auto &e : list) {
      if (e.ssid == s) {
        if (r > e.rssi) e.rssi = r;
        found = true;
        break;
      }
    }
    if (!found) list.push_back({s, r, op});
  }
  WiFi.scanDelete();
  std::sort(list.begin(), list.end(), [](const NetEntry &a, const NetEntry &b) {
    return a.rssi > b.rssi;
  });

  JsonDocument d;
  d["ok"] = true;
  d["fw"] = FW_VERSION;
  d["chip"] = ESP.getChipModel();
  d["ap"] = g_apSsid;
  d["saved_ssid"] = g_wifiSsid;
  d["lang"] = g_uiLang;
  bool conn = (WiFi.status() == WL_CONNECTED);
  d["connected"] = conn;
  d["ip"] = conn ? WiFi.localIP().toString() : String("");
  JsonArray arr = d["networks"].to<JsonArray>();
  size_t lim = min((size_t)20, list.size());
  for (size_t i = 0; i < lim; i++) {
    JsonObject o = arr.add<JsonObject>();
    o["ssid"] = list[i].ssid;
    o["rssi"] = list[i].rssi;
    o["open"] = list[i].open;
  }
  httpSendJson(d);
}

static void httpWifiLang() {
  String lg;
  if (server.hasArg("lang")) {
    lg = server.arg("lang");
  } else {
    String body = server.arg("plain");
    JsonDocument doc;
    if (!deserializeJson(doc, body) && doc["lang"].is<const char *>()) {
      lg = String(doc["lang"].as<const char *>());
    }
  }
  lg.trim();
  lg.toLowerCase();
  g_uiLang = (lg == "ru") ? "ru" : "en";
  saveLangToNvs(g_uiLang);
  JsonDocument d;
  d["ok"] = true;
  d["lang"] = g_uiLang;
  httpSendJson(d);
}

static void httpWifiSave() {
  String ssid, pass;
  bool resetReq = false;
  if (server.hasArg("ssid")) {
    ssid = server.arg("ssid");
    pass = server.arg("pass");
    resetReq = (server.arg("reset") == "1");
  } else {
    String body = server.arg("plain");
    JsonDocument doc;
    if (!deserializeJson(doc, body)) {
      if (doc["ssid"].is<const char *>()) ssid = String(doc["ssid"].as<const char *>());
      if (doc["pass"].is<const char *>()) pass = String(doc["pass"].as<const char *>());
      if (doc["lang"].is<const char *>()) {
        String lg = String(doc["lang"].as<const char *>());
        lg.toLowerCase();
        g_uiLang = (lg == "ru") ? "ru" : "en";
        saveLangToNvs(g_uiLang);
      }
      resetReq = doc["reset"] | false;
    }
  }
  ssid.trim();
  if (resetReq) {
    saveWifiToNvs("", "");
    g_wifiSsid = "";
    g_wifiPass = "";
    g_wifiFromNvs = false;
    WiFi.disconnect(false, false);
    startSetupAp();
    JsonDocument d;
    d["ok"] = true;
    d["reset"] = true;
    d["ap"] = g_apSsid;
    httpSendJson(d);
    return;
  }
  if (ssid.length() == 0 || ssid.length() > 32) {
    JsonDocument d;
    d["ok"] = false;
    d["connected"] = false;
    d["error"] = "Invalid network name (SSID)";
    httpSendJson(d);
    return;
  }

  saveWifiToNvs(ssid, pass);
  g_wifiSsid = ssid;
  g_wifiPass = pass;
  g_wifiFromNvs = true;
  ntpStarted = false;
  g_mdnsStarted = false;

  WiFi.mode(g_apActive ? WIFI_AP_STA : WIFI_STA);
  WiFi.setSleep(false);
  WiFi.disconnect(false, false);
  delay(80);
  WiFi.begin(g_wifiSsid.c_str(), g_wifiPass.c_str());

  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && (uint32_t)(millis() - t0) < 12500) {
    if (g_apActive) dnsServer.processNextRequest();
    delay(150);
    yield();
  }

  bool conn = (WiFi.status() == WL_CONNECTED);
  JsonDocument d;
  d["ok"] = true;
  d["connected"] = conn;
  if (conn) {
    startNtpIfReady();
    startMdnsIfReady();
    d["ip"] = WiFi.localIP().toString();
    d["host"] = "kled-gateway.local";
    if (g_apActive) {
      // Keep Setup AP up for 3.5 s so the phone receives this JSON reply with the new LAN IP!
      g_apStopAtMs = millis() + 3500;
    }
  } else {
    g_wifiLostSinceMs = millis();
    if (!g_apActive) startSetupAp();
    d["error"] = "Не удалось подключиться за 12 с — проверьте пароль и диапазон 2.4 ГГц";
  }
  httpSendJson(d);
}

static void httpRpc() {
  String body = server.arg("plain");
  g_out = "";
  handleCommand(body);
  if (g_out.length() == 0) g_out = "{\"ok\":false,\"error\":\"empty reply\",\"kind\":\"device\"}";
  server.send(200, "application/json", g_out);
}

static void httpNotFound() {
  if (isApClient()) {
    server.sendHeader("Location", "http://192.168.4.1/wifi", true);
    server.send(302, "text/plain", "");
    return;
  }
  server.send(404, "application/json", "{\"ok\":false,\"error\":\"not found\"}");
}

static bool g_otaOk = false;
static String g_otaErr;

struct RawMediaSession {
  uint8_t *buf = nullptr;
  size_t cap = 0;
  size_t got = 0;
  String err;
};
static RawMediaSession g_rawMedia;

static void resetRawMedia() {
  if (g_rawMedia.buf) {
    free(g_rawMedia.buf);
    g_rawMedia.buf = nullptr;
  }
  g_rawMedia.cap = 0;
  g_rawMedia.got = 0;
  g_rawMedia.err = "";
  g_showMediaInFlight = false;
}

static void httpShowMediaRaw() {
  HTTPRaw &raw = server.raw();
  if (raw.status == RAW_START) {
    resetRawMedia();
    g_showMediaInFlight = true;
    markBleActivity();
    if (!adoptedNow()) adoptedCount++;
    adoptedAtMs = millis();
    int cl = server.clientContentLength();
    size_t maxAllowed = psramFound() ? (128 * 1024) : (40 * 1024);
    if (cl <= 0 || (size_t)cl > maxAllowed) {
      g_rawMedia.err = (cl <= 0) ? "empty media body" : "media too large";
      return;
    }
    size_t total = (size_t)cl;
    g_rawMedia.buf = (uint8_t *)ps_malloc(total);
    if (!g_rawMedia.buf) g_rawMedia.buf = (uint8_t *)malloc(total);
    if (!g_rawMedia.buf) {
      g_rawMedia.err = "out of memory";
      return;
    }
    g_rawMedia.cap = total;
    g_rawMedia.got = 0;
  } else if (raw.status == RAW_WRITE) {
    if (g_rawMedia.err.length() > 0 || !g_rawMedia.buf) return;
    if (g_rawMedia.got + raw.currentSize > g_rawMedia.cap) {
      g_rawMedia.err = "body overflow";
      return;
    }
    memcpy(g_rawMedia.buf + g_rawMedia.got, raw.buf, raw.currentSize);
    g_rawMedia.got += raw.currentSize;
  } else if (raw.status == RAW_ABORTED) {
    resetRawMedia();
    g_rawMedia.err = "upload aborted";
  }
}

static String headerOrArg(const char *hdr, const char *argName) {
  if (server.hasHeader(hdr)) {
    String v = server.header(hdr);
    v.trim();
    if (v.length()) return v;
  }
  if (server.hasArg(argName)) {
    String v = server.arg(argName);
    v.trim();
    if (v.length()) return v;
  }
  return String("");
}

static void httpShowMediaDone() {
  markBleActivity();
  auto sendMediaErr = [](const char *msg, const char *kind) {
    resetRawMedia();
    JsonDocument d;
    d["ok"] = false;
    d["error"] = msg;
    d["kind"] = kind;
    httpSendJson(d);
  };

  if (!bleReady) {
    sendMediaErr("panel not connected", "ble");
    return;
  }
  if (g_rawMedia.err.length() > 0) {
    String e = g_rawMedia.err;
    sendMediaErr(e.c_str(), "device");
    return;
  }
  if (!g_rawMedia.buf || g_rawMedia.got == 0 || g_rawMedia.got != g_rawMedia.cap) {
    sendMediaErr("incomplete media body", "device");
    return;
  }

  String name = headerOrArg("X-Media-Name", "name");
  if (!name.length()) name = "dyn000001";
  String primeName = headerOrArg("X-Prime-Name", "prime_name");
  String speedStr = headerOrArg("X-Media-Speed", "speed");
  String mtuStr = headerOrArg("X-Media-Mtu", "mtu");
  String primeLenStr = headerOrArg("X-Prime-Len", "prime_len");

  int speed = speedStr.length() ? speedStr.toInt() : 600;
  uint16_t mtu = mtuStr.length() ? (uint16_t)max(23L, min(512L, mtuStr.toInt())) : bleMtu;
  size_t primeLen = primeLenStr.length() ? (size_t)max(0L, primeLenStr.toInt()) : 0;

  if (primeLen >= g_rawMedia.got) {
    sendMediaErr("invalid prime_len", "device");
    return;
  }
  size_t gifLen = g_rawMedia.got - primeLen;

  g_out = "";
  bool primed = false;
  if (primeName.length() > 0) {
    if (primeLen > 0) {
      uint8_t *pCopy = (uint8_t *)ps_malloc(primeLen);
      if (!pCopy) pCopy = (uint8_t *)malloc(primeLen);
      if (!pCopy) {
        sendMediaErr("out of memory", "device");
        return;
      }
      memcpy(pCopy, g_rawMedia.buf, primeLen);
      if (!uploadFileCore(0, primeName.c_str(), pCopy, primeLen, mtu, false)) {
        String errOut = g_out;
        resetRawMedia();
        if (errOut.length() == 0) errOut = "{\"ok\":false,\"error\":\"prime upload failed\",\"kind\":\"device\"}";
        server.send(200, "application/json", errOut);
        return;
      }
      g_out = "";
    }
    uint8_t pPl[36];
    size_t pPlLen = buildShowImgPayload(primeName.c_str(), pPl);
    if (pPlLen > 0) sendPanelCmdAcked(BLE_CMD_SHOW_IMG, pPl, pPlLen, 150);
    primed = true;
  }

  uint8_t *gifBuf = nullptr;
  if (primeLen == 0) {
    // Zero-copy handoff of the PSRAM buffer directly to uploadFileCore.
    gifBuf = g_rawMedia.buf;
    g_rawMedia.buf = nullptr;
  } else {
    gifBuf = (uint8_t *)ps_malloc(gifLen);
    if (!gifBuf) gifBuf = (uint8_t *)malloc(gifLen);
    if (!gifBuf) {
      sendMediaErr("out of memory", "device");
      return;
    }
    memcpy(gifBuf, g_rawMedia.buf + primeLen, gifLen);
    free(g_rawMedia.buf);
    g_rawMedia.buf = nullptr;
  }
  resetRawMedia();

  g_out = "";
  if (!uploadFileCore(0, name.c_str(), gifBuf, gifLen, mtu, false)) {
    if (g_out.length() == 0) g_out = "{\"ok\":false,\"error\":\"gif upload failed\",\"kind\":\"device\"}";
    server.send(200, "application/json", g_out);
    return;
  }

  uint8_t gPl[36];
  size_t gPlLen = buildShowGifPayload(name.c_str(), speed, gPl);
  bool acked = (gPlLen > 0) ? sendPanelCmdAcked(BLE_CMD_SHOW_GIF, gPl, gPlLen, 180) : false;

  JsonDocument res;
  res["ok"] = true;
  res["fw"] = FW_VERSION;
  res["fast_media"] = true;
  res["primed"] = primed;
  res["acked"] = acked;
  httpSendJson(res);
}

static void httpOtaChunk() {
  HTTPUpload &upload = server.upload();
  if (upload.status == UPLOAD_FILE_START) {
    g_otaOk = false;
    g_otaErr = "";
    resetRawMedia();
    l2ClearAll();
    closeBle(false);
    if (!Update.begin(UPDATE_SIZE_UNKNOWN)) {
      g_otaErr = Update.errorString();
    }
  } else if (upload.status == UPLOAD_FILE_WRITE) {
    if (g_otaErr.length() == 0) {
      if (Update.write(upload.buf, upload.currentSize) != upload.currentSize) {
        g_otaErr = Update.errorString();
      }
      yield();
    }
  } else if (upload.status == UPLOAD_FILE_END) {
    if (g_otaErr.length() == 0) {
      if (Update.end(true)) g_otaOk = true;
      else g_otaErr = Update.errorString();
    }
  }
}

static void httpOtaDone() {
  JsonDocument d;
  d["ok"] = g_otaOk;
  d["fw"] = FW_VERSION;
  if (!g_otaOk) d["error"] = g_otaErr.length() ? g_otaErr : String("ota failed");
  httpSendJson(d);
  if (g_otaOk) {
    delay(400);
    ESP.restart();
  }
}

// ----------------------------------------------------------- Display UI ---

#if defined(KLED_DISPLAY_EINK_T3S3)

static uint16_t nextUtf8Cp(const char *&p) {
  uint8_t c0 = (uint8_t)*p;
  if (!c0) return 0;
  p++;
  if (c0 < 0x80) return c0;
  if ((c0 & 0xE0) == 0xC0) {
    uint8_t c1 = (uint8_t)*p;
    if ((c1 & 0xC0) != 0x80) return '?';
    p++;
    return (uint16_t)(((c0 & 0x1F) << 6) | (c1 & 0x3F));
  }
  if ((c0 & 0xF0) == 0xE0) {
    uint8_t c1 = (uint8_t)*p;
    if ((c1 & 0xC0) != 0x80) return '?';
    p++;
    uint8_t c2 = (uint8_t)*p;
    if ((c2 & 0xC0) != 0x80) return '?';
    p++;
    return (uint16_t)(((c0 & 0x0F) << 12) | ((c1 & 0x3F) << 6) | (c2 & 0x3F));
  }
  while (((uint8_t)*p & 0xC0) == 0x80) p++;
  return '?';
}

static bool findEpdGlyph(const EpdFont &font, uint16_t cp, EpdGlyph &out) {
  int lo = 0, hi = (int)font.count - 1;
  while (lo <= hi) {
    int mid = (lo + hi) >> 1;
    uint16_t mcp = pgm_read_word(&font.glyphs[mid].codepoint);
    if (mcp == cp) {
      memcpy_P(&out, &font.glyphs[mid], sizeof(EpdGlyph));
      return true;
    }
    if (mcp < cp) lo = mid + 1;
    else hi = mid - 1;
  }
  if (cp != 0x20) return findEpdGlyph(font, 0x20, out);
  memset(&out, 0, sizeof(EpdGlyph));
  out.xAdvance = 4;
  return false;
}

static int epdTextWidth(const EpdFont &font, const String &text) {
  const char *p = text.c_str();
  int total = 0;
  int lastTrim = 0;
  while (*p) {
    uint16_t cp = nextUtf8Cp(p);
    if (!cp) break;
    EpdGlyph g;
    findEpdGlyph(font, cp, g);
    total += g.xAdvance;
    lastTrim = (g.width > 0 && g.xAdvance > g.width) ? (g.xAdvance - g.width) : 0;
  }
  return max(0, total - lastTrim);
}

static void epdPutText(int x, int y, const EpdFont &font, const String &text, uint16_t color) {
  const char *p = text.c_str();
  int cx = x;
  while (*p) {
    uint16_t cp = nextUtf8Cp(p);
    if (!cp) break;
    EpdGlyph g;
    findEpdGlyph(font, cp, g);
    for (uint8_t ry = 0; ry < g.height; ry++) {
      uint16_t bits = pgm_read_word(&font.bitmap[g.bitmapOffset + ry]);
      if (!bits) continue;
      int dy = y + g.yOffset + ry;
      for (uint8_t rx = 0; rx < g.width; rx++) {
        if (bits & (1U << (15 - rx))) {
          epd.drawPixel(cx + g.xOffset + rx, dy, color);
        }
      }
    }
    cx += g.xAdvance;
  }
}

static int einkRssiBars(int rssi) {
  if (rssi >= 0) return 0;
  if (rssi >= -60) return 4;
  if (rssi >= -70) return 3;
  if (rssi >= -80) return 2;
  return 1;
}

static void einkDrawBars(int x, int yBottom, int level) {
  static const int kH[4] = {3, 6, 8, 10};
  for (int i = 0; i < 4; i++) {
    int bx = x + i * 4;
    if (i < level) {
      epd.fillRect(bx, yBottom - kH[i] + 1, 2, kH[i], GxEPD_BLACK);
    } else {
      epd.fillRect(bx, yBottom - 1, 2, 2, GxEPD_BLACK);
    }
  }
}

static void einkDraw(const EinkSnapshot &s, bool usePartial) {
  if (!epdOk) return;
  bool ru = (strcmp(s.lang, "ru") == 0);
  epd.setRotation(3);  // landscape 250x122

  if (!s.wifi && s.apMode) {
    epd.setFullWindow();
    String apName = String(s.apSsid).length() ? String(s.apSsid) : String("kLed-Gateway");
    String ver = "v" FW_VERSION;
    epd.firstPage();
    do {
      epd.fillScreen(GxEPD_WHITE);
      epd.fillRect(0, 0, 250, 24, GxEPD_BLACK);
      epdPutText(7, 5, kEpdFont_LabelBold, ru ? "kLed · ШЛЮЗ" : "kLed · GW", GxEPD_WHITE);
      String hdr = ru ? "НАСТРОЙКА" : "SETUP";
      epdPutText(104 + max(0, (98 - epdTextWidth(kEpdFont_LabelBold, hdr)) / 2), 5, kEpdFont_LabelBold, hdr, GxEPD_WHITE);
      epdPutText(243 - epdTextWidth(kEpdFont_Mono12, ver), 6, kEpdFont_Mono12, ver, GxEPD_WHITE);

      epd.drawRoundRect(5, 28, 240, 76, 4, GxEPD_BLACK);
      epdPutText(12, 34, kEpdFont_LabelBold, ru ? "1. Подключитесь к Wi-Fi:" : "1. Connect to Wi-Fi:", GxEPD_BLACK);
      epdPutText(12, 54, kEpdFont_Mono14B, apName, GxEPD_BLACK);
      epd.drawFastHLine(12, 74, 226, GxEPD_BLACK);
      epdPutText(12, 82, kEpdFont_Mono12, ru ? "2. Откройте: http://192.168.4.1" : "2. Open: http://192.168.4.1", GxEPD_BLACK);

      String foot = String("MAC ") + String(s.mac);
      epdPutText(6, 108, kEpdFont_Mono12, foot, GxEPD_BLACK);
    } while (epd.nextPage());
    epd.powerOff();
    return;
  }

  if (usePartial) {
    epd.setPartialWindow(0, 0, epd.width(), epd.height());
  } else {
    epd.setFullWindow();
  }

  String ipText = String(s.ip).length() ? String(s.ip) : String(ru ? "нет сети" : "no network");
  String pn = String(s.panel).length() ? String(s.panel) : String(ru ? "панель" : "panel");
  if (pn.length() > 12) pn = pn.substring(0, 12);
  String wifiText = s.wifi
      ? (String("Wi-Fi ") + String(s.rssi) + (ru ? " дБм" : " dBm"))
      : String(ru ? "Wi-Fi нет" : "Wi-Fi N/A");
  String bleRssiText;
  if (s.bleReady && s.bleRssi < 0) bleRssiText = String("BLE ") + String(s.bleRssi) + (ru ? " дБм" : " dBm");
  else if (s.bleReady) bleRssiText = String("BLE —");
  else bleRssiText = String(ru ? "BLE нет" : "BLE N/A");
  String bottomText = s.bleReady ? (String("BLE ") + String(s.bleAddr)) : (String("MAC ") + String(s.mac));
  String autoBadge = (!s.adopted && String(s.autoTip).length()) ? String(s.autoTip) : String("");
  int wifiBars = s.wifi ? einkRssiBars(s.rssi) : 0;
  int bleBars = (s.bleReady && s.bleRssi < 0) ? einkRssiBars(s.bleRssi) : 0;

  epd.firstPage();
  do {
    epd.fillScreen(GxEPD_WHITE);

    // 1) Inverted black top bar (24 px tall)
    epd.fillRect(0, 0, 250, 24, GxEPD_BLACK);
    epdPutText(7, 5, kEpdFont_LabelBold, ru ? "kLed · ШЛЮЗ" : "kLed · GW", GxEPD_WHITE);
    int ipW = epdTextWidth(kEpdFont_Mono14B, ipText);
    epdPutText(104 + max(0, (98 - ipW) / 2), 5, kEpdFont_Mono14B, ipText, GxEPD_WHITE);
    String ver = "v" FW_VERSION;
    epdPutText(243 - epdTextWidth(kEpdFont_Mono12, ver), 6, kEpdFont_Mono12, ver, GxEPD_WHITE);

    // 2) Left card (x=5..121, y=28..103): kLed connection + Wi-Fi signal
    epd.drawRoundRect(5, 28, 117, 76, 4, GxEPD_BLACK);
    if (s.adopted) epd.fillCircle(14, 38, 3, GxEPD_BLACK);
    else epd.drawCircle(14, 38, 3, GxEPD_BLACK);
    epdPutText(22, 32, kEpdFont_LabelBold, "kLed", GxEPD_BLACK);
    if (s.adopted) {
      epdPutText(12, 53, kEpdFont_LabelBold, ru ? "ПОДКЛЮЧЁН" : "CONNECTED", GxEPD_BLACK);
    } else {
      String offTxt = ru ? "НЕТ СВЯЗИ" : "NO LINK";
      int ow = epdTextWidth(kEpdFont_LabelBold, offTxt);
      epd.fillRoundRect(11, 50, ow + 12, 18, 2, GxEPD_BLACK);
      epdPutText(11 + 6, 53, kEpdFont_LabelBold, offTxt, GxEPD_WHITE);
    }
    epd.drawFastHLine(11, 76, 105, GxEPD_BLACK);
    einkDrawBars(11, 95, wifiBars);
    epdPutText(115 - epdTextWidth(kEpdFont_Mono12, wifiText), 84, kEpdFont_Mono12, wifiText, GxEPD_BLACK);

    // 3) Right card (x=128..244, y=28..103): PANEL + BLE signal
    epd.drawRoundRect(128, 28, 117, 76, 4, GxEPD_BLACK);
    if (s.bleReady) epd.fillCircle(137, 38, 3, GxEPD_BLACK);
    else epd.drawCircle(137, 38, 3, GxEPD_BLACK);
    epdPutText(145, 32, kEpdFont_LabelBold, ru ? "ПАНЕЛЬ" : "PANEL", GxEPD_BLACK);
    if (s.bleReady) {
      epdPutText(135, 53, kEpdFont_Mono14B, pn, GxEPD_BLACK);
    } else {
      String pOff = ru ? "НЕТ СВЯЗИ" : "NO LINK";
      int pw = epdTextWidth(kEpdFont_LabelBold, pOff);
      epd.fillRoundRect(134, 50, pw + 12, 18, 2, GxEPD_BLACK);
      epdPutText(134 + 6, 53, kEpdFont_LabelBold, pOff, GxEPD_WHITE);
    }
    epd.drawFastHLine(134, 76, 105, GxEPD_BLACK);
    einkDrawBars(134, 95, bleBars);
    epdPutText(238 - epdTextWidth(kEpdFont_Mono12, bleRssiText), 84, kEpdFont_Mono12, bleRssiText, GxEPD_BLACK);

    // 4) Clean footer
    epdPutText(6, 108, kEpdFont_Mono12, bottomText, GxEPD_BLACK);
    if (autoBadge.length()) {
      int bw = epdTextWidth(kEpdFont_Mono12, autoBadge) + 10;
      int bx = 244 - bw;
      epd.drawRoundRect(bx, 106, bw, 15, 2, GxEPD_BLACK);
      epdPutText(bx + 5, 108, kEpdFont_Mono12, autoBadge, GxEPD_BLACK);
    }
  } while (epd.nextPage());
  epd.powerOff();
}

static void displayTask(void *arg) {
  (void)arg;
  SPI.begin(EDP_CLK_PIN, -1, EDP_MOSI_PIN, EDP_CS_PIN);
  epd.init(0, true, 2, false);
  epd.setRotation(3);
  epdOk = true;
  uint32_t drawnSeq = 0;
  uint32_t partialCount = 0;
  bool firstDraw = true;
  bool lastApMode = false;
  for (;;) {
    uint32_t seq = einkSeq;
    if (seq == drawnSeq) {
      vTaskDelay(pdMS_TO_TICKS(150));
      continue;
    }
    // Defer E-Paper SPI refresh while BLE transfers/scans are active and for 3 s afterwards.
    if (!firstDraw) {
      uint32_t lastBle = g_lastBleActivityMs;
      if (up.active || g_showMediaInFlight || g_scanning ||
          (lastBle != 0 && (uint32_t)(millis() - lastBle) < 3000U)) {
        vTaskDelay(pdMS_TO_TICKS(200));
        continue;
      }
    }
    vTaskDelay(pdMS_TO_TICKS(250));
    if (!firstDraw) {
      uint32_t lastBle = g_lastBleActivityMs;
      if (up.active || g_showMediaInFlight || g_scanning ||
          (lastBle != 0 && (uint32_t)(millis() - lastBle) < 3000U)) {
        continue;
      }
    }
    seq = einkSeq;
    EinkSnapshot snap;
    portENTER_CRITICAL(&einkMux);
    snap = einkShared;
    portEXIT_CRITICAL(&einkMux);
    drawnSeq = seq;
    bool fullRefresh = firstDraw || (snap.apMode != lastApMode) || (partialCount >= 12);
    if (fullRefresh) {
      partialCount = 0;
    } else {
      partialCount++;
    }
    firstDraw = false;
    lastApMode = snap.apMode;
    einkDraw(snap, !fullRefresh);
    vTaskDelay(pdMS_TO_TICKS(120));
  }
}

#elif defined(KLED_DISPLAY_OLED_SSD1306)

static void oledDraw(const EinkSnapshot &s) {
  if (!oledOk) return;
  bool ru = (strcmp(s.lang, "ru") == 0);
  oled.clearBuffer();
  oled.setFont(u8g2_font_6x12_t_cyrillic);
  oled.drawBox(0, 0, 128, 14);
  oled.setDrawColor(0);
  oled.drawUTF8(3, 11, "kLed GW");
  oled.drawUTF8(86, 11, "v" FW_VERSION);
  oled.setDrawColor(1);

  if (!s.wifi && s.apMode) {
    oled.drawUTF8(2, 28, ru ? "Wi-Fi точка:" : "Wi-Fi AP:");
    oled.drawUTF8(2, 42, String(s.apSsid).length() ? s.apSsid : "kLed-Gateway");
    oled.drawUTF8(2, 58, "http://192.168.4.1");
  } else {
    String l1 = s.wifi ? (String("IP: ") + String(s.ip)) : String(ru ? "Wi-Fi: поиск..." : "Wi-Fi: scanning...");
    String l2 = String("kLed: ") + (s.adopted ? (ru ? "ОНЛАЙН" : "ONLINE") : (ru ? "ОЖИДАНИЕ" : "WAITING"));
    if (s.wifi) l2 += String(" (") + String(s.rssi) + ")";
    String l3 = String("BLE: ") + (s.bleReady ? (String(s.panel).length() ? String(s.panel) : String("OK")) : String(ru ? "нет" : "none"));
    if (s.bleReady && s.bleRssi < 0) l3 += String(" (") + String(s.bleRssi) + ")";
    oled.drawUTF8(2, 28, l1.c_str());
    oled.drawUTF8(2, 44, l2.c_str());
    oled.drawUTF8(2, 60, l3.c_str());
  }
  oled.sendBuffer();
}

static void displayTask(void *arg) {
  (void)arg;
#if OLED_SDA_PIN >= 0 && OLED_SCL_PIN >= 0
  Wire.begin(OLED_SDA_PIN, OLED_SCL_PIN);
#else
  Wire.begin();
#endif
  // Auto-probe I2C address first so boards without an attached OLED never hang or crash.
  Wire.beginTransmission(OLED_I2C_ADDR);
  if (Wire.endTransmission() != 0) {
    oledOk = false;
    vTaskDelete(nullptr);
    return;
  }
  oled.setI2CAddress(OLED_I2C_ADDR << 1);
  oled.begin();
  oledOk = true;
  uint32_t drawnSeq = 0;
  for (;;) {
    uint32_t seq = einkSeq;
    if (seq == drawnSeq) {
      vTaskDelay(pdMS_TO_TICKS(150));
      continue;
    }
    EinkSnapshot snap;
    portENTER_CRITICAL(&einkMux);
    snap = einkShared;
    portEXIT_CRITICAL(&einkMux);
    drawnSeq = seq;
    oledDraw(snap);
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}

#endif  // KLED_DISPLAY_*

static void pushDisplaySnapshot(bool adopted, bool wifi, bool apMode, bool armed,
                                int rssiOut, int bleRssiOut, const String &ip,
                                const String &apName, const String &pn,
                                const String &ba, const String &mac, const String &autoTip) {
#if KLED_HAS_DISPLAY
  portENTER_CRITICAL(&einkMux);
  einkShared.adopted = adopted;
  einkShared.bleReady = bleReady;
  einkShared.wifi = wifi;
  einkShared.apMode = apMode;
  einkShared.autoArmed = armed;
  einkShared.rssi = rssiOut;
  einkShared.bleRssi = bleRssiOut;
  strlcpy(einkShared.ip, ip.c_str(), sizeof(einkShared.ip));
  strlcpy(einkShared.apSsid, apName.c_str(), sizeof(einkShared.apSsid));
  strlcpy(einkShared.panel, pn.c_str(), sizeof(einkShared.panel));
  strlcpy(einkShared.bleAddr, ba.c_str(), sizeof(einkShared.bleAddr));
  strlcpy(einkShared.mac, mac.c_str(), sizeof(einkShared.mac));
  strlcpy(einkShared.autoTip, autoTip.c_str(), sizeof(einkShared.autoTip));
  strlcpy(einkShared.lang, g_uiLang.c_str(), sizeof(einkShared.lang));
  portEXIT_CRITICAL(&einkMux);
  einkSeq = einkSeq + 1;
#else
  (void)adopted; (void)wifi; (void)apMode; (void)armed;
  (void)rssiOut; (void)bleRssiOut; (void)ip; (void)apName;
  (void)pn; (void)ba; (void)mac; (void)autoTip;
#endif
}

// --------------------------------------------------------------- wifi/setup ---

static void wifiEnsure() {
  static uint32_t lastTry = 0;
  static int tries = 0;

  if (g_apActive && g_apStopAtMs != 0 && (int32_t)(millis() - g_apStopAtMs) >= 0) {
    if (WiFi.status() == WL_CONNECTED) {
      stopSetupAp();
    } else {
      g_apStopAtMs = 0;
    }
  }

  if (WiFi.status() == WL_CONNECTED) {
    g_wifiLostSinceMs = 0;
    startNtpIfReady();
    startMdnsIfReady();
    if (g_apActive && g_apStopAtMs == 0 && WiFi.softAPgetStationNum() == 0) {
      stopSetupAp();
    }
    return;
  }

  g_mdnsStarted = false;
  if (g_wifiLostSinceMs == 0) g_wifiLostSinceMs = millis();

  // No Wi-Fi credentials configured at all -> stay in Setup AP mode.
  if (!g_wifiSsid.length()) {
    if (!g_apActive) startSetupAp();
    return;
  }

  // Saved Wi-Fi has been unreachable for >= 20 s -> open Setup AP so user can reconfigure
  // while still periodically retrying the saved router when no phone is connected to the AP.
  if (!g_apActive && (uint32_t)(millis() - g_wifiLostSinceMs) >= 20000) {
    startSetupAp();
  }

  uint32_t retryIv = g_apActive ? 30000U : 7000U;
  if ((uint32_t)(millis() - lastTry) < retryIv) return;
  if (g_apActive && WiFi.softAPgetStationNum() > 0) return;  // don't disrupt active portal user
  lastTry = millis();
  tries++;
  if (!g_apActive && (tries % 3 == 1)) {
    WiFi.disconnect(true, false);
    delay(80);
    WiFi.mode(WIFI_STA);
  } else {
    WiFi.disconnect(false, false);
  }
  WiFi.begin(g_wifiSsid.c_str(), g_wifiPass.c_str());
}

// ------------------------------------------------ Improv Wi-Fi Serial v1.0 ---

static void improvSendPacket(uint8_t type, const uint8_t *data, uint8_t len) {
  uint8_t hdr[9] = {'I', 'M', 'P', 'R', 'O', 'V', 0x01, type, len};
  uint8_t csum = 0;
  for (int i = 0; i < 9; i++) csum = (uint8_t)(csum + hdr[i]);
  for (uint8_t i = 0; i < len; i++) csum = (uint8_t)(csum + data[i]);
  Serial.write(hdr, 9);
  if (len > 0 && data) Serial.write(data, len);
  Serial.write(csum);
  Serial.write('\n');
}

static void improvSendState(uint8_t st) {
  improvSendPacket(0x01, &st, 1);
}

static void improvSendError(uint8_t err) {
  improvSendPacket(0x02, &err, 1);
}

static void improvSendRpcResult(uint8_t cmd, const std::vector<String> &strs) {
  std::vector<uint8_t> pl;
  pl.push_back(cmd);
  pl.push_back(0);  // placeholder for inner strings byte length
  for (const auto &s : strs) {
    size_t sl = min((size_t)120, (size_t)s.length());
    if (pl.size() + 1 + sl > 250) break;
    pl.push_back((uint8_t)sl);
    for (size_t i = 0; i < sl; i++) pl.push_back((uint8_t)s[i]);
  }
  pl[1] = (uint8_t)(pl.size() - 2);
  improvSendPacket(0x04, pl.data(), (uint8_t)pl.size());
}

static void improvHandleRpc(const uint8_t *data, uint8_t len) {
  if (len < 2) {
    improvSendError(0x01);
    return;
  }
  uint8_t cmd = data[0];
  uint8_t dlen = data[1];
  if ((int)dlen + 2 > (int)len) {
    improvSendError(0x01);
    return;
  }
  if (cmd == 0x01) {  // Send Wi-Fi Settings
    if (dlen < 2) { improvSendError(0x01); return; }
    uint8_t slen = data[2];
    if (3 + slen > 2 + dlen) { improvSendError(0x01); return; }
    String ssid;
    for (uint8_t i = 0; i < slen; i++) ssid += (char)data[3 + i];
    uint8_t plen = (3 + slen < 2 + dlen) ? data[3 + slen] : 0;
    if (4 + slen + plen > 2 + dlen) { improvSendError(0x01); return; }
    String pass;
    for (uint8_t i = 0; i < plen; i++) pass += (char)data[4 + slen + i];
    ssid.trim();
    if (!ssid.length() || ssid.length() > 32) {
      improvSendError(0x01);
      return;
    }
    improvSendError(0x00);
    improvSendState(0x03);  // Provisioning

    saveWifiToNvs(ssid, pass);
    g_wifiSsid = ssid;
    g_wifiPass = pass;
    g_wifiFromNvs = true;
    ntpStarted = false;
    g_mdnsStarted = false;

    WiFi.mode(g_apActive ? WIFI_AP_STA : WIFI_STA);
    WiFi.setSleep(false);
    WiFi.disconnect(false, false);
    delay(60);
    WiFi.begin(g_wifiSsid.c_str(), g_wifiPass.c_str());

    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && (uint32_t)(millis() - t0) < 12500) {
      delay(150);
      yield();
    }
    if (WiFi.status() == WL_CONNECTED) {
      startNtpIfReady();
      startMdnsIfReady();
      if (g_apActive) stopSetupAp();
      improvSendState(0x04);  // Provisioned
      String url = String("http://") + WiFi.localIP().toString();
      improvSendRpcResult(0x01, {url});
    } else {
      g_wifiLostSinceMs = millis();
      if (!g_apActive) startSetupAp();
      improvSendError(0x03);  // Unable to connect
      improvSendState(0x02);  // Authorized / Ready
    }
  } else if (cmd == 0x02) {  // Identify
    improvSendError(0x00);
#if KLED_STATUS_LED_PIN >= 0
    for (int i = 0; i < 4; i++) {
      digitalWrite(KLED_STATUS_LED_PIN, (i & 1) ? LOW : HIGH);
      delay(90);
    }
#endif
    improvSendRpcResult(0x02, {});
  } else if (cmd == 0x03) {  // Request Current State
    improvSendError(0x00);
    if (WiFi.status() == WL_CONNECTED) {
      improvSendState(0x04);
      improvSendRpcResult(0x03, {String("http://") + WiFi.localIP().toString()});
    } else {
      improvSendState(0x02);
    }
  } else if (cmd == 0x04) {  // Request Device Info
    improvSendError(0x00);
    improvSendRpcResult(0x04, {
      String("kLed BLE Gateway"),
      String(FW_VERSION),
      String(ESP.getChipModel()),
      String(KLED_DISPLAY_NAME),
    });
  } else if (cmd == 0x05) {  // Scan Wi-Fi Networks
    improvSendError(0x00);
    int n = WiFi.scanNetworks(false, false);
    std::vector<String> seen;
    for (int i = 0; i < n && seen.size() < 16; i++) {
      String s = WiFi.SSID(i);
      s.trim();
      if (!s.length()) continue;
      bool dup = false;
      for (const auto &ex : seen) {
        if (ex == s) { dup = true; break; }
      }
      if (dup) continue;
      seen.push_back(s);
      String rssiStr = String(WiFi.RSSI(i));
      String authStr = (WiFi.encryptionType(i) == WIFI_AUTH_OPEN) ? String("NO") : String("YES");
      improvSendRpcResult(0x05, {s, rssiStr, authStr});
    }
    WiFi.scanDelete();
    improvSendRpcResult(0x05, {});  // End-of-list sentinel
  } else {
    improvSendError(0x02);  // Unknown RPC
  }
}

static void serviceImprovSerial() {
  static uint8_t buf[270];
  static size_t pos = 0;
  static uint32_t lastByteMs = 0;
  static const uint8_t kMagic[6] = {'I', 'M', 'P', 'R', 'O', 'V'};

  while (Serial.available() > 0) {
    int c = Serial.read();
    if (c < 0) break;
    uint32_t now = millis();
    if (pos > 0 && (uint32_t)(now - lastByteMs) > 800) pos = 0;
    lastByteMs = now;
    uint8_t b = (uint8_t)c;

    if (pos < 6) {
      if (b == kMagic[pos]) {
        buf[pos++] = b;
      } else if (b == kMagic[0]) {
        buf[0] = b;
        pos = 1;
      } else {
        pos = 0;
      }
      continue;
    }
    buf[pos++] = b;
    if (pos == 7 && b != 0x01) {
      pos = 0;
      continue;
    }
    if (pos >= 9) {
      uint8_t dlen = buf[8];
      size_t needed = (size_t)9 + (size_t)dlen + 1;
      if (needed > sizeof(buf)) {
        pos = 0;
        continue;
      }
      if (pos == needed) {
        uint8_t csum = 0;
        for (size_t i = 0; i < needed - 1; i++) csum = (uint8_t)(csum + buf[i]);
        uint8_t got = buf[needed - 1];
        uint8_t ptype = buf[7];
        pos = 0;
        if (csum == got && ptype == 0x03) {
          improvHandleRpc(buf + 9, dlen);
        } else if (csum != got) {
          improvSendError(0x01);
        }
      }
    }
  }
}

void setup() {
  Serial.begin(115200);
#if defined(ARDUINO_USB_CDC_ON_BOOT) && ARDUINO_USB_CDC_ON_BOOT
  Serial.setTxTimeoutMs(0);
#endif
#if KLED_STATUS_LED_PIN >= 0
  pinMode(KLED_STATUS_LED_PIN, OUTPUT);
  digitalWrite(KLED_STATUS_LED_PIN, LOW);
#endif
  delay(200);
  notifLock = xSemaphoreCreateMutex();
  loadNvsState();
  if (savedPanel.name.length()) panelName = savedPanel.name;

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  g_apSsid = makeApSsid();

#if KLED_HAS_DISPLAY
  xTaskCreatePinnedToCore(displayTask, "disp", 12288, nullptr, KLED_BG_TASK_PRIO, nullptr, KLED_BG_TASK_CORE);
#endif

  if (g_wifiSsid.length() > 0) {
    WiFi.begin(g_wifiSsid.c_str(), g_wifiPass.c_str());
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && (uint32_t)(millis() - t0) < 20000) {
      delay(250);
    }
    if (WiFi.status() == WL_CONNECTED) {
      startNtpIfReady();
      startMdnsIfReady();
    } else {
      g_wifiLostSinceMs = millis();
      startSetupAp();
    }
  } else {
    g_wifiLostSinceMs = millis();
    startSetupAp();
    pushDisplaySnapshot(false, false, true, false, 0, 0, "", g_apSsid, "", "", WiFi.macAddress(), "");
  }

  BLEDevice::init("kLed-GW");
#if defined(CONFIG_BLUEDROID_ENABLED)
  BLEDevice::setCustomGapHandler(onBleGapEvent);
#endif

  static const char *kMediaHeaderKeys[] = {
    "X-Media-Name", "X-Media-Speed", "X-Media-Mtu", "X-Prime-Name", "X-Prime-Len"
  };
  server.collectHeaders(kMediaHeaderKeys, 5);
  server.enableCORS(true);
  server.on("/", HTTP_GET, httpRoot);
  server.on("/status", HTTP_GET, httpStatus);
  server.on("/wifi", HTTP_GET, httpWifiPortal);
  server.on("/wifi/lang", HTTP_POST, httpWifiLang);
  server.on("/wifi/scan", HTTP_GET, httpWifiScan);
  server.on("/wifi/save", HTTP_POST, httpWifiSave);
  server.on("/generate_204", HTTP_GET, httpCaptiveRedirect);
  server.on("/gen_204", HTTP_GET, httpCaptiveRedirect);
  server.on("/hotspot-detect.html", HTTP_GET, httpCaptiveRedirect);
  server.on("/library/test/success.html", HTTP_GET, httpCaptiveRedirect);
  server.on("/ncsi.txt", HTTP_GET, httpCaptiveRedirect);
  server.on("/connecttest.txt", HTTP_GET, httpCaptiveRedirect);
  server.on("/fwlink", HTTP_GET, httpCaptiveRedirect);
  server.on("/rpc", HTTP_POST, httpRpc);
  server.on("/panel/show_media", HTTP_POST, httpShowMediaDone, httpShowMediaRaw);
  server.on("/ota", HTTP_POST, httpOtaDone, httpOtaChunk);
  server.onNotFound(httpNotFound);
  server.begin();
}

void loop() {
  serviceImprovSerial();
  wifiEnsure();
  if (g_apActive) dnsServer.processNextRequest();
  if (WiFi.status() == WL_CONNECTED || g_apActive) server.handleClient();
  if (bleLinkLost && !bleIntentionalClose) {
    serviceBle();
  }
  autoAlarmTick();
  autoSleepTick();

#if KLED_STATUS_LED_PIN >= 0
  {
    static uint32_t lastLedMs = 0;
    static bool ledOn = false;
    uint32_t nowLed = millis();
    if (WiFi.status() == WL_CONNECTED && bleReady) {
      if (!ledOn) { digitalWrite(KLED_STATUS_LED_PIN, HIGH); ledOn = true; }
    } else {
      uint32_t iv = g_apActive ? 250U : 800U;
      if ((uint32_t)(nowLed - lastLedMs) >= iv) {
        lastLedMs = nowLed;
        ledOn = !ledOn;
        digitalWrite(KLED_STATUS_LED_PIN, ledOn ? HIGH : LOW);
      }
    }
  }
#endif

  static String lastBaseSig;
  static uint32_t lastCheck = 0;
  static uint32_t lastRssiSample = 0;
  static int shownRssi = 0;
  static int lastObservedRssi = 0;
  static bool rssiInit = false;
  static uint32_t lastBleRssiSample = 0;
  static uint32_t lastBleRssiSeq = 0;
  static int shownBleRssi = 0;
  static int lastObservedBleRssi = 0;
  static bool bleRssiInit = false;
  static uint32_t lastSignalRedrawMs = 0;
  const uint32_t kRssiSampleIvMs = 60000U;         // poll RSSI at most once per 60 s when BLE is idle
  const uint32_t kSignalRedrawMinIvMs = 1500000U;  // redraw display for signal bars at most every 25 min

  auto rssiBarsFor = [](int rssi) -> int {
    if (rssi >= 0) return 0;
    if (rssi >= -60) return 4;
    if (rssi >= -70) return 3;
    if (rssi >= -80) return 2;
    return 1;
  };

  uint32_t now = millis();
  if ((uint32_t)(now - lastCheck) >= 300) {
    lastCheck = now;
    bool bleQuiet = !up.active && !g_showMediaInFlight && !g_scanning &&
                    (g_lastBleActivityMs == 0 || (uint32_t)(now - g_lastBleActivityMs) >= 3000U);
    bool adopted = adoptedNow();
    bool wifi = WiFi.status() == WL_CONNECTED;
    bool armed = (autoCfg.synced && autoCfg.enabled && countActiveAlarms() > 0) || (sleepCfg.synced && sleepCfg.enabled);
    String autoTip;
    if (!adopted) {
      bool ru = (g_uiLang == "ru");
      if (autoState == AUTO_SUNRISE || autoState == AUTO_RING) autoTip = ru ? "РАССВЕТ!" : "SUNRISE!";
      else if (autoState == AUTO_SLEEP || autoState == AUTO_SLEEP_DIM) autoTip = ru ? "РЕЖИМ СНА" : "SLEEP MODE";
      else if (armed) autoTip = ru ? "АВТО-БУД" : "AUTO-ALARM";
    }
    String ip = wifi ? WiFi.localIP().toString() : String("");
    if (wifi && (!rssiInit || (bleQuiet && (uint32_t)(now - lastRssiSample) >= kRssiSampleIvMs))) {
      lastRssiSample = now;
      int cur = WiFi.RSSI();
      if (!rssiInit) {
        rssiInit = true;
        shownRssi = cur;
      }
      lastObservedRssi = cur;
    }
    if (!wifi) {
      rssiInit = false;
    }

    if (bleReady && bleQuiet) {
      uint32_t wantBleIv = bleRssiInit ? kRssiSampleIvMs : 3500U;
      if ((uint32_t)(now - lastBleRssiSample) >= wantBleIv) {
        lastBleRssiSample = now;
        requestBleRssiSample();
      }
    }
    if (bleReady) {
      uint32_t seq = g_liveBleRssiSeq;
      int curBle = g_liveBleRssi;
      if (seq != lastBleRssiSeq && curBle < 0) {
        lastBleRssiSeq = seq;
        maybeUpdateBlePhy(curBle);
        if (!bleRssiInit) {
          bleRssiInit = true;
          shownBleRssi = curBle;
        }
        lastObservedBleRssi = curBle;
      }
    } else {
      bleRssiInit = false;
    }

    String pn = bleReady ? (panelName.length() ? panelName : String("панель")) : String("");
    String ba = bleReady ? bleAddr : String("");
    String baseSig = String(adopted ? "a1" : "a0") + "|" + (wifi ? "w1" : "w0") + "|" +
                     (g_apActive ? "p1" : "p0") + "|" + ip + "|" + g_apSsid + "|" + g_uiLang + "|" +
                     (bleReady ? "b1" : "b0") + "|" + pn + "|" + ba + "|" + (armed ? "m1" : "m0") + "|" + autoTip;
    bool stateChanged = (baseSig != lastBaseSig);
    bool signalDue = false;
    if (!stateChanged && bleQuiet && (uint32_t)(now - lastSignalRedrawMs) >= kSignalRedrawMinIvMs) {
      bool wifiBarChanged = wifi && rssiInit &&
                            (rssiBarsFor(lastObservedRssi) != rssiBarsFor(shownRssi) ||
                             abs(lastObservedRssi - shownRssi) >= 8);
      bool bleBarChanged = bleReady && bleRssiInit &&
                           (rssiBarsFor(lastObservedBleRssi) != rssiBarsFor(shownBleRssi) ||
                            abs(lastObservedBleRssi - shownBleRssi) >= 8);
      signalDue = wifiBarChanged || bleBarChanged;
    }
    if (stateChanged || signalDue) {
      lastBaseSig = baseSig;
      lastSignalRedrawMs = now;
      if (wifi && rssiInit) shownRssi = lastObservedRssi;
      if (bleReady && bleRssiInit) shownBleRssi = lastObservedBleRssi;
      int rssiOut = (wifi && rssiInit) ? shownRssi : 0;
      int bleRssiOut = (bleReady && bleRssiInit) ? shownBleRssi : 0;
      pushDisplaySnapshot(adopted, wifi, g_apActive, armed, rssiOut, bleRssiOut,
                          ip, g_apSsid, pn, ba, WiFi.macAddress(), autoTip);
    }
  }

  delay(1);
}

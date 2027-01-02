#!/usr/bin/env bash
# Build clean, secret-free factory firmware images (0x0) for all 5 ESP32 board profiles
# and package them as gzipped assets + manifest.json in ../web/firmware/ for 1-click Web Serial flashing.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -x "${SCRIPT_DIR}/.venv/bin/pio" ]]; then
  PIO="${SCRIPT_DIR}/.venv/bin/pio"
elif [[ -x "${HOME}/.platformio/penv/bin/pio" ]]; then
  PIO="${HOME}/.platformio/penv/bin/pio"
else
  PIO="pio"
fi
GW_DIR="${SCRIPT_DIR}/kled_gateway"
OUT_DIR="${SCRIPT_DIR}/../web/firmware"

mkdir -p "${OUT_DIR}"

ENVS=(
  "lilygo-t3s3-epaper"
  "esp32-headless"
  "esp32s3-headless"
  "esp32c3-headless"
  "esp32-oled"
)

echo "Building clean public firmware v2.9.0 (KLED_CLEAN_PUBLIC_BUILD=1, secrets.h & host paths excluded)..."
cd "${GW_DIR}"
PLATFORMIO_BUILD_FLAGS="-DKLED_CLEAN_PUBLIC_BUILD=1 -ffile-prefix-map=${HOME}=/home/builder -ffile-prefix-map=/${HOME}=/home/builder" "${PIO}" run \
  -e lilygo-t3s3-epaper \
  -e esp32-headless \
  -e esp32s3-headless \
  -e esp32c3-headless \
  -e esp32-oled

for env_name in "${ENVS[@]}"; do
  fbin="${GW_DIR}/.pio/build/${env_name}/firmware.factory.bin"
  obin="${GW_DIR}/.pio/build/${env_name}/firmware.bin"
  if [[ ! -f "${fbin}" ]]; then
    echo "ERROR: missing ${fbin}" >&2
    exit 1
  fi
  if [[ ! -f "${obin}" ]]; then
    echo "ERROR: missing ${obin}" >&2
    exit 1
  fi
  gzip -9 -c "${fbin}" > "${OUT_DIR}/${env_name}.factory.bin.gz"
done

cat > "${OUT_DIR}/catalog.json" <<'JSON'
{
  "fw_version": "2.9.0",
  "improv": true,
  "boards": [
    {
      "id": "lilygo-t3s3-epaper",
      "name": "LilyGo T3S3 V1 · E-Paper 2.13\"",
      "name_ru": "LilyGo T3S3 V1 · E-Paper 2.13\"",
      "chip": "ESP32-S3",
      "display": "E-Paper 2.13\" (DEPG0213BN)",
      "file": "lilygo-t3s3-epaper.factory.bin.gz"
    },
    {
      "id": "esp32-headless",
      "name": "Classic ESP32 (WROOM / DevKit) · no display",
      "name_ru": "ESP32 классическая (WROOM / DevKit) · без экрана",
      "chip": "ESP32",
      "display": "No display",
      "file": "esp32-headless.factory.bin.gz"
    },
    {
      "id": "esp32s3-headless",
      "name": "ESP32-S3 (DevKit / SuperMini) · no display",
      "name_ru": "ESP32-S3 (DevKit / SuperMini) · без экрана",
      "chip": "ESP32-S3",
      "display": "No display",
      "file": "esp32s3-headless.factory.bin.gz"
    },
    {
      "id": "esp32c3-headless",
      "name": "ESP32-C3 (SuperMini / DevKitM) · no display",
      "name_ru": "ESP32-C3 (SuperMini / DevKitM) · без экрана",
      "chip": "ESP32-C3",
      "display": "No display",
      "file": "esp32c3-headless.factory.bin.gz"
    },
    {
      "id": "esp32-oled",
      "name": "ESP32 + I2C OLED 0.96\" / 1.3\" (128×64, 0x3C)",
      "name_ru": "ESP32 + I2C OLED 0.96\" / 1.3\" (128×64, 0x3C)",
      "chip": "ESP32",
      "display": "I2C OLED 128×64",
      "file": "esp32-oled.factory.bin.gz"
    }
  ]
}
JSON

ls -lh "${OUT_DIR}"

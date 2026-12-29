#!/usr/bin/env bash
# Start the PixelJoy BLE bridge on the host machine (macOS / Linux / Windows via Git Bash).
# Usage: ./run.sh            (listens on 0.0.0.0:8765 so the ESP32 gateway can reach it)
#        BRIDGE_HOST=127.0.0.1 ./run.sh   (local-only)
#        BRIDGE_PORT=9000 ./run.sh
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -d .venv ]]; then
  python3 -m venv .venv
fi
./.venv/bin/pip install -q --disable-pip-version-check -r requirements.txt

exec ./.venv/bin/python -m uvicorn bridge:app \
  --host "${BRIDGE_HOST:-0.0.0.0}" \
  --port "${BRIDGE_PORT:-8765}"

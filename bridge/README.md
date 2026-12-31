# PixelJoy BLE bridge

Small HTTP service on the host that owns the Bluetooth connection to the panel.
Docker Desktop (macOS) cannot reach CoreBluetooth, so the future web container
will call this bridge at `http://host.docker.internal:8765`.

Built on [`pixeljoy-ble`](https://github.com/rgr4y/pixeljoy-ble).

## Run

```bash
cd bridge
./run.sh              # creates .venv, installs deps, listens on 127.0.0.1:8765
```

Before first use: quit the PixelJoy phone app (it holds the BLE connection) and
keep the panel powered. On macOS the first scan asks for Bluetooth permission
for the terminal that launched `run.sh`.

Environment: `BRIDGE_HOST` (default `127.0.0.1`), `BRIDGE_PORT` (default `8765`),
`BRIDGE_LOG` (`INFO`).

## Verified on

`P0AE_E721` — P0AE, 64×16, AC6951C, firmware 1.8.9 (2026-12-24):
scan, connect, power, brightness, text, image (PNG), GIF, clock — all OK.

## API

All bodies are JSON unless noted. Errors: `409` not connected, `502` BLE/panel error,
`400` bad input, `404` no panel found on connect.

| Method | Path | Body / form | What |
|---|---|---|---|
| GET | `/health` | — | `{ok, connected}` |
| GET | `/scan?timeout=8&all=false` | — | list of panels `{address, name, rssi, uuids, model}` |
| POST | `/connect` | `{name?, address?, timeout?}` | scan and connect (replaces existing connection) |
| POST | `/disconnect` | — | drop connection, release panel for the phone app |
| GET | `/status` | — | `{connected, name, address, model, firmware}` |
| POST | `/power` | `{on: true}` | panel on/off |
| POST | `/brightness` | `{level: 1..100}` | brightness |
| POST | `/text` | `{text, color: "00ff88", speed: 0..255, rainbow?: 0..255, font_path?: bold\|regular\|narrow, font_size?: 6..16}` | scrolling text (≤600 chars, Cyrillic) |
| POST | `/image` | multipart `file`, `fit=stretch|contain|cover` | PNG/JPG, resized to the panel |
| POST | `/gif` | multipart `file`, `speed=0..1050` | GIF, frames resized to the panel |
| POST | `/stage` | multipart `file`, `kind=image\|gif`, `fit`, `speed`, `raw`, `prime` | upload into an inactive panel slot WITHOUT changing the visible screen; returns `{kind, name, bytes, prime_name?, prime_builtin?}`. With `kind=gif&prime=true` the first GIF frame is also uploaded as a PNG slot so `/show` enters image mode before GIF mode (works around the AC6951C ignoring GIF→GIF SHOW_GIF). Never reuses the active or pending slot. |
| POST | `/show` | `{kind: "image"\|"gif", name, speed?}` | atomically display media already uploaded with `/stage` (tiny SHOW_IMG/SHOW_GIF command); returns `{ok, kind, name, primed, acked}` (`acked: false` means no A1 panel ACK arrived) |
| POST | `/text/preview` | `{text, color, rainbow?, font_path?, font_size?}` | PNG strip rendered exactly as sent |
| POST | `/clock` | `{style: 0..9, h24, date, color}` | firmware clock (web uses its own styles) |
| POST | `/raw` | `{cmd: 0..255, payload: "hex", wait: 1}` | raw `A0` frame, returns replies |

## Examples

```bash
curl -s localhost:8765/scan?timeout=8
curl -s -X POST localhost:8765/connect -H 'Content-Type: application/json' -d '{"name":"P0AE"}'
curl -s -X POST localhost:8765/brightness -H 'Content-Type: application/json' -d '{"level":50}'
curl -s -X POST localhost:8765/text -H 'Content-Type: application/json' -d '{"text":"HELLO","color":"00ff88"}'
curl -s -X POST localhost:8765/image -F file=@cat.png -F fit=cover
curl -s -X POST localhost:8765/gif -F file=@anim.gif -F speed=700
```

## Notes

- One connection at a time: while connected here the phone app cannot connect;
  `POST /disconnect` releases the panel.
- Operations are serialized by an `asyncio.Lock`; an upload takes a few seconds.
- The bridge keeps the connection after connect; if the panel drops it, call
  `/connect` again.

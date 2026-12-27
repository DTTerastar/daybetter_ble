# DayBetter BLE (Home Assistant)

Local Bluetooth control for DayBetter "P06C" LED strips (BLE name `P06C_xxxx`). No cloud, no app.
These are **not** ELK-BLEDOM clones; they use a different framed protocol, decoded from the DayBetter Android app.

## Features
- On/off, RGB, brightness, simulated color temperature (2000–6500 K; the strip is RGB-only)
- `transition` fades, including long ones (minutes)
- Auto-discovery via Bluetooth; one config entry per strip
- Idle-hold connection, latest-command-wins, retry on stale link
- Reads the strip's real settings after a command or on `homeassistant.update_entity`; a strip that doesn't answer keeps its assumed state. Whether it answers can depend on the Bluetooth radio: the test strips answer an ESPHome Bluetooth proxy and a Mac, but not one Linux machine's USB adapter (Atheros `0cf3:311e`), which can still control them
- A strip that can't be reached shows as unavailable and gets the wanted settings when it is back

Close the phone app first: a strip accepts only one BLE connection at a time.

## Install
HACS → custom repository → this repo (Integration), or copy `custom_components/daybetter_ble` into your config. Restart, then add from the discovered devices.

## Library
`custom_components/daybetter_ble/daybetter` does all the Bluetooth and doesn't use Home Assistant. To print what the strips in range report, without changing them:

```
pip install bleak bleak-retry-connector
cd custom_components/daybetter_ble && python -m daybetter -v
```

Tests: `python -m unittest discover tests` (the light entity tests are skipped without Home Assistant).

## Protocol notes
- Service `0000e06c-…`, write `0000a06c-0000-1000-8000-00805f9b34fb` (write **with** response; the strip confirms each write), notify `0000f06c-…`.
- Frame: `A0 | cmd | len(data)+3 | data… | CRC16-Modbus` (init `FFFF`, poly `A001`, low byte first).
- `0x11` power (`01`/`00`), `0x12` light mode (`C8`), `0x04` color `r g b` + segments `1..20`, `0x03` brightness `percent` + segments `1..20`.
- Reading: subscribe, `0x00` + `CCHIP`, answer `0x01` + `CCHIP` + the reply's last two bytes XOR `24 4C`, then `0x10 01`. Replies start with `A1`; the state has 8 header bytes (on, mode, –, percent, …), then `r g b percent` for each of 20 segments.
- **Never send segment numbers above 20.** Segments 21–60 made test strips go erratic and stop advertising until power-cycled.
- Send the whole color/brightness as one frame; splitting into small writes makes the color visibly sweep.

Unofficial, unaffiliated with DayBetter. Tested on two P06C strips only. Use at your own risk.

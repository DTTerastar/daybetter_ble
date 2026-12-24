# DayBetter BLE (Home Assistant)

Local Bluetooth control for DayBetter "P06C" LED strips (BLE name `P06C_xxxx`). No cloud, no app.
These are **not** ELK-BLEDOM clones; they use a different framed protocol, decoded from the DayBetter Android app.

## Features
- On/off, RGB, brightness, simulated color temperature (2000–6500 K; the strip is RGB-only)
- `transition` fades, including long ones (minutes)
- Auto-discovery via Bluetooth; one config entry per strip
- Reads the strip's real settings after each command, if the strip reports them (see below)
- Idle-hold connection, latest-command-wins, retry on stale link

Close the phone app first: a strip accepts only one BLE connection at a time.

## Install
HACS → custom repository → this repo (Integration), or copy `custom_components/daybetter_ble` into your config. Restart, then add from the discovered devices.

## Protocol notes
- Service `0000e06c-…`, write `0000a06c-0000-1000-8000-00805f9b34fb` (write **with** response; the strip confirms each write), notify `0000f06c-…`.
- Frame: `A0 | cmd | len(data)+3 | data… | CRC16-Modbus` (init `FFFF`, poly `A001`, low byte first).
- `0x11` power (`01`/`00`), `0x12` light mode (`C8`), `0x04` color `r g b` + segments `1..20`, `0x03` brightness `percent` + segments `1..20`.
- State query, from the app's code: subscribe to notify, then `0x00` `CCHIP` → reply with two challenge bytes → `0x01` `CCHIP` + challenge XOR `24 4C` → `0x10` `01`. Replies start with `A1`. The `0x10` reply has power, mode, six more bytes, then `r g b percent` for each of 20 segments. **Not yet seen from a real strip**; a silent strip keeps its assumed state.
- The integration does not poll. To pick up changes made elsewhere, call `homeassistant.update_entity`; that also asks a previously silent strip again.
- **Never send segment numbers above 20.** Segments 21–60 made test strips go erratic and stop advertising until power-cycled.
- Send the whole color/brightness as one frame; splitting into small writes makes the color visibly sweep.

Unofficial, unaffiliated with DayBetter. Tested on two P06C strips only. Use at your own risk.

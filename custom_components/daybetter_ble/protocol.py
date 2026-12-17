"""DayBetter P06C BLE protocol (decoded from com.th.daybetter 1.9.7).

Frame: A0 | cmd | len(data+3) | data... | CRC16-Modbus (low byte first).
"""
from __future__ import annotations

SERVICE_UUID = "0000e06c-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000a06c-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000f06c-0000-1000-8000-00805f9b34fb"

CMD_COLOR = 0x04
CMD_BRIGHTNESS = 0x03
CMD_POWER = 0x11
CMD_MODE = 0x12
MODE_LIGHT = 0xC8
SEGMENTS = list(range(1, 21))  # app's "all segments" for these strips


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def pack(cmd: int, *data: int) -> bytes:
    frame = bytes([0xA0, cmd, len(data) + 3, *data])
    crc = crc16(frame)
    return frame + bytes([crc & 0xFF, crc >> 8])


def power(on: bool) -> list[bytes]:
    return [pack(CMD_POWER, 1 if on else 0)]


def light_mode() -> list[bytes]:
    return [pack(CMD_MODE, MODE_LIGHT)]


def color(r: int, g: int, b: int) -> list[bytes]:
    # one 28-byte write covers all segments, so the strip changes at once
    # (needs the ~247 byte ATT MTU this link negotiates; verified on hardware)
    return [pack(CMD_COLOR, r, g, b, *SEGMENTS)]


def brightness(percent: int) -> list[bytes]:
    return [pack(CMD_BRIGHTNESS, max(0, min(100, percent)), *SEGMENTS)]


def _selfcheck() -> None:
    assert pack(CMD_MODE, MODE_LIGHT).hex() == "a01204c88177"  # app's hardcoded frame
    assert power(True)[0].hex() == "a0110401b121"  # verified on hardware
    assert power(False)[0].hex() == "a011040070e1"
    assert color(255, 0, 0)[0].hex() == "a0041aff00000102030405060708090a0b0c0d0e0f1011121314db95"
    assert color(0, 0, 255)[0].hex() == "a0041a0000ff0102030405060708090a0b0c0d0e0f1011121314ca65"
    assert len(color(1, 2, 3)) == len(brightness(50)) == 1


if __name__ == "__main__":
    _selfcheck()
    print("protocol ok")

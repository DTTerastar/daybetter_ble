"""DayBetter P06C BLE protocol (decoded from com.th.daybetter 1.9.7).

Frame: A0 | cmd | len(data+3) | data... | CRC16-Modbus (low byte first).
Replies are the same with A1 in front.
"""
from __future__ import annotations

from typing import NamedTuple

SERVICE_UUID = "0000e06c-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000a06c-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000f06c-0000-1000-8000-00805f9b34fb"

CMD_COLOR = 0x04
CMD_BRIGHTNESS = 0x03
CMD_HELLO = 0x00
CMD_HELLO_ANSWER = 0x01
CMD_STATE = 0x10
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


def hello() -> bytes:
    return pack(CMD_HELLO, *b"CCHIP")


def hello_answer(challenge: bytes) -> bytes:
    return pack(CMD_HELLO_ANSWER, *b"CCHIP", challenge[5] ^ 0x24, challenge[6] ^ 0x4C)


def query_state() -> bytes:
    return pack(CMD_STATE, 1)


def parse(frame: bytes) -> tuple[int, bytes] | None:
    """Reply -> (cmd, data), or None if it is not a complete, valid frame."""
    if len(frame) < 5 or frame[0] != 0xA1 or frame[2] != len(frame) - 2:
        return None
    if crc16(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
        return None
    return frame[1], frame[3:-2]


class State(NamedTuple):
    on: bool
    light_mode: bool  # False while a built-in scene runs
    rgb: tuple[int, int, int]
    pct: int


def decode_state(data: bytes) -> State | None:
    # 8 header bytes, then r g b percent for each of 20 segments, then optional extras
    if len(data) < 88:
        return None
    # ponytail: segment 1 speaks for the strip; we always set all 20 alike
    return State(data[0] != 0, data[1] == MODE_LIGHT, tuple(data[8:11]), data[11])


def _selfcheck() -> None:
    assert pack(CMD_MODE, MODE_LIGHT).hex() == "a01204c88177"  # app's hardcoded frame
    assert power(True)[0].hex() == "a0110401b121"  # verified on hardware
    assert power(False)[0].hex() == "a011040070e1"
    assert color(255, 0, 0)[0].hex() == "a0041aff00000102030405060708090a0b0c0d0e0f1011121314db95"
    assert color(0, 0, 255)[0].hex() == "a0041a0000ff0102030405060708090a0b0c0d0e0f1011121314ca65"
    assert len(color(1, 2, 3)) == len(brightness(50)) == 1
    assert hello().hex() == "a000084343484950acca"
    assert query_state().hex() == "a0100401e0e1"
    assert hello_answer(b"CCHIP\x12\x34").hex() == "a0010a43434849503678669c"
    # synthetic reply: no real one has been captured yet
    data = bytes([1, MODE_LIGHT, 0, 50, 1, 1, 0, 50]) + bytes([9, 8, 7, 42]) * 20
    body = bytes([0xA1, CMD_STATE, len(data) + 3]) + data
    reply = body + crc16(body).to_bytes(2, "little")
    assert parse(reply) == (CMD_STATE, data)
    assert decode_state(data) == (True, True, (9, 8, 7), 42)
    assert parse(reply[:-1]) is parse(reply[:-1] + b"\0") is parse(b"") is None
    assert decode_state(data[:87]) is None


if __name__ == "__main__":
    _selfcheck()
    print("protocol ok")

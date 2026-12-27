"""Library tests against a fake strip that answers with frames recorded from real ones.

Run: python -m unittest discover tests
"""
import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components/daybetter_ble"))

from bleak.exc import BleakError  # noqa: E402
from bleak_retry_connector import BleakNotFoundError  # noqa: E402
from daybetter import Settings, State, Strip, device, protocol  # noqa: E402

# recorded 2026-12-27 from two strips, on at 30% in a warm white
HELLO = bytes.fromhex("a1000a43434849500606aee9")
WELCOME = bytes.fromhex("a1010943434849500016e1")
STATE = bytes.fromhex(
    "a1106901c8051e32550000" + "ffc79f1e" * 20 + "0100000100010214003c01000002e6f5"
)
STATE_2 = bytes.fromhex(
    "a1106901c8031e32320000" + "ffc79f1e" * 20 + "0100000100010214003c010000027ce0"
)
WARM = Settings(True, (255, 199, 159), 30)


class FakeStrip:
    """Stands in for the Bluetooth client of a connected strip."""

    def __init__(self, on_disconnect=None):
        self.is_connected = True
        self.on_disconnect = on_disconnect
        self.log: list[bytes] = []
        self.notify = None
        self.silent = False
        self.hang = False
        self.refuse = 0
        self.state = STATE

    async def start_notify(self, uuid, callback):
        assert uuid == protocol.NOTIFY_UUID and self.notify is None
        self.notify = callback

    async def write_gatt_char(self, uuid, frame, response):
        assert uuid == protocol.WRITE_UUID and response is True
        if not self.is_connected:
            raise BleakError("not connected")
        if self.hang:
            await asyncio.sleep(60)
        if self.refuse:
            self.refuse -= 1
            raise BleakError("Failed to initiate write")
        assert protocol.crc16(frame[:-2]) == int.from_bytes(frame[-2:], "little")
        self.log.append(frame)
        if self.notify and not self.silent:
            if frame == bytes.fromhex("a000084343484950acca"):
                self.notify(None, bytearray(HELLO))
            elif frame == bytes.fromhex("a0010a4343484950224ae849"):
                self.notify(None, bytearray(WELCOME))
            elif frame == bytes.fromhex("a0100401e0e1"):
                self.notify(None, bytearray(self.state))

    async def disconnect(self):
        self.is_connected = False
        if self.on_disconnect:
            self.on_disconnect(self)

    @property
    def commands(self):
        return [f[1] for f in self.log]


class StripTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.links: list[FakeStrip] = []
        self.setup = lambda link: None
        self.in_range = True

        async def connect(_cls, _device, _name, disconnected_callback, ble_device_callback):
            assert ble_device_callback() is not None
            link = FakeStrip(disconnected_callback)
            self.setup(link)
            self.links.append(link)
            return link

        fast = dict(FRAME_GAP=0, READY_RETRY=0, WRITE_TIMEOUT=0.05, REPLY_TIMEOUT=0.02)
        for name, value in {**fast, "establish_connection": connect}.items():
            patcher = patch.object(device, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.strip = Strip("AA", lambda: object() if self.in_range else None)

    async def asyncTearDown(self):
        await self.strip.disconnect()

    def test_recorded_frames(self):
        for frame in (STATE, STATE_2):
            cmd, data = protocol.parse(frame)
            self.assertEqual((cmd, len(data)), (protocol.CMD_STATE, 102))
            self.assertEqual(protocol.decode_state(data), State(True, True, WARM.rgb, 30))
        self.assertIsNone(protocol.parse(STATE[:-1] + b"\0"))
        self.assertIsNone(protocol.parse(b""))
        self.assertIsNone(protocol.decode_state(bytes(87)))

    def test_command_frames(self):
        self.assertEqual(protocol.power(True)[0].hex(), "a0110401b121")
        self.assertEqual(protocol.power(False)[0].hex(), "a011040070e1")
        self.assertEqual(protocol.light_mode()[0].hex(), "a01204c88177")
        self.assertEqual(
            protocol.color(255, 0, 0)[0].hex(),
            "a0041aff00000102030405060708090a0b0c0d0e0f1011121314db95",
        )
        self.assertEqual(protocol.brightness(150)[0][3], 100)

    async def test_reads_state(self):
        self.assertEqual(await self.strip.read(), State(True, True, WARM.rgb, 30))
        await self.strip.read()  # same link: no second handshake
        self.assertEqual(self.links[0].commands, [0, 1, 0x10, 0x10])

    async def test_new_link_repeats_handshake(self):
        await self.strip.read()
        await self.links[0].disconnect()
        await self.strip.read()
        self.assertEqual(self.links[1].commands, [0, 1, 0x10])

    async def test_silent_strip(self):
        self.setup = lambda link: setattr(link, "silent", True)
        self.assertIsNone(await self.strip.read())
        self.assertTrue(await self.strip.apply(WARM))

    async def test_sends_only_changes(self):
        await self.strip.apply(WARM)
        await self.strip.apply(WARM._replace(pct=40))
        await self.strip.apply(WARM._replace(pct=40))
        await self.strip.apply(Settings(False, WARM.rgb, 40))
        await self.strip.apply(WARM)
        everything = [0x11, 0x12, 4, 3]
        self.assertEqual(self.links[0].commands, [*everything, 3, 0x11, *everything])

    async def test_read_state_counts_as_sent(self):
        await self.strip.read()
        await self.strip.apply(WARM._replace(pct=50))
        self.assertEqual(self.links[0].commands, [0, 1, 0x10, 3])

    async def test_force_resends(self):
        await self.strip.apply(WARM)
        await self.strip.apply(WARM, force=True)
        self.assertEqual(self.links[0].commands, [0x11, 0x12, 4, 3] * 2)

    async def test_newest_command_wins(self):
        calls = [self.strip.apply(WARM._replace(pct=p)) for p in (10, 20, 30)]
        # the first is already on its way; the second is overtaken while it waits
        self.assertEqual(await asyncio.gather(*calls), [True, False, True])
        self.assertEqual(self.links[0].log[-1][3], 30)

    async def test_waits_for_fresh_link(self):
        self.setup = lambda link: setattr(link, "refuse", 3)
        await self.strip.apply(WARM)
        self.assertEqual(len(self.links), 1)

    async def test_unanswered_write_reconnects(self):
        self.setup = lambda link: setattr(link, "hang", not self.links)
        await self.strip.apply(WARM)
        self.assertEqual(self.links[1].commands, [0x11, 0x12, 4, 3])

    async def test_out_of_range(self):
        self.in_range = False
        with self.assertRaises(BleakNotFoundError):
            await self.strip.apply(WARM)
        self.assertFalse(self.strip.busy)

    async def test_cancelled_command_is_not_taken_as_sent(self):
        await self.strip.apply(WARM)
        self.links[0].hang = True
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.01):
                await self.strip.apply(WARM._replace(pct=60))
        self.assertFalse(self.strip.busy)
        await self.strip.apply(WARM._replace(pct=60))
        self.assertEqual(self.links[1].commands, [0x11, 0x12, 4, 3])

    async def test_idle_link_is_released(self):
        with patch.object(device, "IDLE_DISCONNECT", 0.02):
            await self.strip.apply(WARM)
            self.assertTrue(self.strip.busy)
            await asyncio.sleep(0.05)
        self.assertFalse(self.strip.busy or self.links[0].is_connected)

    def test_no_home_assistant(self):
        for path in Path(device.__file__).parent.glob("*.py"):
            self.assertNotIn("import homeassistant", path.read_text())
            self.assertNotIn("from homeassistant", path.read_text())


if __name__ == "__main__":
    unittest.main()

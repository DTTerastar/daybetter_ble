"""Light entity tests. Need Home Assistant. Run: python -m unittest discover tests"""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

try:
    import homeassistant  # noqa: F401
except ImportError as err:
    raise unittest.SkipTest("needs Home Assistant") from err

sys.path.insert(0, str(Path(__file__).parents[1]))

from custom_components.daybetter_ble import light  # noqa: E402
from custom_components.daybetter_ble.daybetter import Settings, State  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402


class FakeStrip:
    def __init__(self, *_):
        self.sent, self.busy, self.gone, self.hang, self.state, self.reads = [], False, False, False, None, 0

    async def apply(self, want, *, force=False):
        if self.gone:
            raise OSError("gone")
        if self.hang:
            await asyncio.sleep(60)
        self.sent.append((want, force))
        return True

    async def read(self):
        self.reads += 1
        await asyncio.sleep(0)
        return self.state

    async def disconnect(self):
        pass


class LightTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name, value in {"Strip": FakeStrip, "RETURN_RETRY": 0.02, "FADE_MIN_STEP": 0.01}.items():
            patcher = patch.object(light, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.light = light.DayBetterLight(SimpleNamespace(data={"address": "AA", "name": "x"}))
        self.light.hass = Mock(loop=asyncio.get_running_loop())
        self.light.hass.async_create_task = asyncio.create_task
        # like Home Assistant: a task runs at once, up to its first real wait
        self.light.hass.async_create_background_task = lambda coro, _name: asyncio.Task(
            coro, eager_start=True
        )
        self.light.async_write_ha_state = Mock()
        self.light._attr_available = True
        self.strip = self.light._strip

    async def heard_again(self):
        self.strip.gone = self.strip.hang = False
        await asyncio.sleep(0.03)
        self.light._on_heard(None)
        await asyncio.sleep(0.01)

    async def test_missed_command_is_sent_on_return(self):
        self.strip.gone = True
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_on(rgb_color=(1, 2, 3), brightness=128)
        self.assertFalse(self.light.available)
        self.light._on_heard(None)
        self.assertIsNone(self.light._returning)  # not yet: tries are spaced
        await self.heard_again()
        self.assertTrue(self.light.available)
        self.assertEqual(self.strip.sent, [(Settings(True, (1, 2, 3), 50), True)])

    async def test_keeps_trying_when_a_try_fails_at_once(self):
        self.light._attr_is_on = self.strip.gone = True
        self.light._on_silent(None)
        await asyncio.sleep(0.03)
        self.light._on_heard(None)
        self.assertFalse(self.light.available)
        await self.heard_again()
        self.assertTrue(self.light.available)

    async def test_missed_off_is_sent_on_return(self):
        self.light._attr_is_on = self.strip.gone = True
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_off()
        await self.heard_again()
        self.assertFalse(self.strip.sent[0][0].on)

    async def test_cancelled_command(self):
        self.strip.hang = True
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.01):
                await self.light.async_turn_on(brightness=255, transition=5)
        self.assertFalse(self.light.available)
        await self.heard_again()
        self.assertEqual(self.strip.sent[0][0].pct, 100)

    async def test_absence(self):
        self.light._on_silent(None)
        self.assertFalse(self.light.available)
        await self.heard_again()
        self.assertTrue(self.light.available)
        self.assertEqual(self.strip.sent, [])  # was off: left alone
        self.light._attr_is_on = True
        self.light._on_silent(None)
        await self.heard_again()
        self.assertEqual(len(self.strip.sent), 1)

    async def test_restart_while_unavailable_keeps_the_settings(self):
        self.strip.gone = True
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_on(color_temp_kelvin=5000, brightness=191)
        saved = self.light.extra_restore_state_data
        new = light.DayBetterLight(SimpleNamespace(data={"address": "AA", "name": "x"}))
        new.hass, new.async_write_ha_state = self.light.hass, Mock()
        new.async_get_last_extra_data = AsyncMock(return_value=saved)
        with patch.object(light, "bluetooth") as ble:
            ble.async_address_present.return_value = True
            await new.async_added_to_hass()
        self.assertFalse(new.available)
        new._on_heard(None)
        await asyncio.sleep(0.01)
        self.assertTrue(new.available)
        self.assertEqual((new.is_on, new.brightness, new.color_temp_kelvin), (True, 191, 5000))
        self.assertEqual(new._strip.sent, [(Settings(True, light._kelvin_rgb(5000), 75), True)])

    async def test_connected_strip_is_not_absent(self):
        self.strip.busy = True
        self.light._on_silent(None)
        self.assertTrue(self.light.available)

    async def test_reports_replace_assumptions(self):
        self.strip.state = State(True, True, (9, 8, 7), 30)
        await self.light.async_turn_on(color_temp_kelvin=3000, brightness=255)
        await asyncio.sleep(0.01)
        self.assertEqual((self.light.rgb_color, self.light.brightness), ((9, 8, 7), 76))
        self.assertEqual(self.light.color_mode, "rgb")

    async def test_matching_report_keeps_color_temperature(self):
        self.strip.state = State(True, True, light._kelvin_rgb(3000), 30)
        await self.light.async_turn_on(color_temp_kelvin=3000, brightness=77)
        await asyncio.sleep(0.01)
        self.assertEqual((self.light.color_temp_kelvin, self.light.brightness), (3000, 77))

    async def test_app_turned_it_off(self):
        self.light._attr_is_on = True
        self.strip.state = State(False, True, (9, 8, 7), 30)
        await self.light.async_update()
        self.assertFalse(self.light.is_on)

    async def test_old_reading_is_ignored(self):
        self.strip.state = State(True, True, (9, 8, 7), 30)
        reading = asyncio.create_task(self.light.async_update())
        await asyncio.sleep(0)
        self.light._commands += 1
        await reading
        self.assertFalse(self.light.is_on)

    async def test_silent_strip_is_asked_once(self):
        for bri in (10, 20, 30):
            await self.light.async_turn_on(brightness=bri)
            await asyncio.sleep(0.01)
        self.assertEqual((self.strip.reads, self.light.brightness), (1, 30))

    async def test_fades(self):
        await self.light.async_turn_on(brightness=255, transition=0.05)
        self.assertEqual(self.strip.reads, 0)  # a slow read must not stall the fade
        await self.light._fade_task
        self.assertEqual((self.strip.sent[0][0].pct, self.strip.sent[-1][0].pct), (1, 100))
        await self.light.async_turn_off(transition=0.05)
        await self.light._fade_task
        self.assertFalse(self.strip.sent[-1][0].on or self.light.is_on)
        self.assertEqual(self.light.brightness, 255)  # for the next turn-on

    async def test_failed_fade_off_is_sent_on_return(self):
        self.light._attr_is_on = self.strip.gone = True
        await self.light.async_turn_off(transition=0.02)
        with self.assertLogs(light._LOGGER, "WARNING"):
            await self.light._fade_task
        self.assertFalse(self.light.available)
        await self.heard_again()
        self.assertFalse(self.strip.sent[0][0].on)


if __name__ == "__main__":
    unittest.main()

"""One RGB + brightness light per P06C strip.

The daybetter library does the Bluetooth; this maps a strip to a Home Assistant light.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from bleak.backends.device import BLEDevice
from homeassistant.components import bluetooth
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.util.color import color_temperature_to_rgb

from . import DOMAIN
from .daybetter import Settings, Strip

_LOGGER = logging.getLogger(__name__)
FADE_MIN_STEP = 1.0  # s; at most one brightness write per second during a fade
RETURN_RETRY = 10.0  # s between tries to reach a strip that is heard but won't connect


def _kelvin_rgb(kelvin: int) -> tuple[int, int, int]:
    """Kelvin -> LED drive levels.

    Home Assistant returns gamma-encoded screen values, but the strip drives its
    LEDs linearly: sent as they are, 2700 K (255, 167, 87) looks cool white.
    """
    return tuple(round(255 * (c / 255) ** 2.2) for c in color_temperature_to_rgb(kelvin))


def _pct(brightness: int) -> int:
    return max(1, round(brightness * 100 / 255))


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([DayBetterLight(entry)])


class DayBetterLight(LightEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_name = None
    # settings are read after a command or on homeassistant.update_entity, never polled
    # (that would keep the phone app out), so they can still be out of date
    _attr_assumed_state = True
    _attr_should_poll = False
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB, ColorMode.COLOR_TEMP}
    _attr_supported_features = LightEntityFeature.TRANSITION
    # simulated on RGB LEDs (no white channel): HA converts kelvin -> RGB
    _attr_min_color_temp_kelvin = 2000
    _attr_max_color_temp_kelvin = 6500

    def __init__(self, entry: ConfigEntry) -> None:
        self._address: str = entry.data[CONF_ADDRESS]
        self._attr_unique_id = self._address
        self._attr_is_on = False
        self._attr_rgb_color = (255, 255, 255)
        self._attr_color_temp_kelvin: int | None = None
        self._attr_brightness = 255
        self._strip = Strip(self._address, self._ble_device)
        self._fade_task: asyncio.Task | None = None
        self._read_task: asyncio.Task | None = None
        self._commands = 0  # to tell whether a reading is still current
        self._silent = False  # strip did not report its settings: stop asking after commands
        self._returning: asyncio.Task | None = None  # resending after an absence
        self._retry_at = 0.0
        self._resend = False  # the strip missed a command
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._address)},
            connections={("bluetooth", self._address)},
            name=entry.data[CONF_NAME],
            manufacturer="DayBetter",
            model="P06C",
        )

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """What to restore: the state itself holds nothing while unavailable."""
        return RestoredExtraData(
            {
                "on": self._attr_is_on,
                "rgb": self._attr_rgb_color,
                "kelvin": self._attr_color_temp_kelvin,
                "brightness": self._attr_brightness,
                "resend": self._resend,
            }
        )

    async def async_added_to_hass(self) -> None:
        if (extra := await self.async_get_last_extra_data()) is not None:
            saved = extra.as_dict()
            self._attr_is_on = saved["on"]
            self._attr_rgb_color = tuple(saved["rgb"])
            self._attr_brightness = saved["brightness"]
            if saved["kelvin"]:
                self._attr_color_temp_kelvin = saved["kelvin"]
                self._attr_color_mode = ColorMode.COLOR_TEMP
            self._resend = saved["resend"]
        elif (last := await self.async_get_last_state()) is not None:  # saved by 0.1.x
            self._attr_is_on = last.state == "on"
            if rgb := last.attributes.get(ATTR_RGB_COLOR):
                self._attr_rgb_color = tuple(rgb)
            if kelvin := last.attributes.get(ATTR_COLOR_TEMP_KELVIN):
                self._attr_color_temp_kelvin = kelvin
                self._attr_rgb_color = _kelvin_rgb(kelvin)
                self._attr_color_mode = ColorMode.COLOR_TEMP
            if (bri := last.attributes.get(ATTR_BRIGHTNESS)) is not None:
                self._attr_brightness = bri
        self._attr_available = bluetooth.async_address_present(
            self.hass, self._address, connectable=True
        ) and not self._resend  # one that missed a command gets it when heard
        self.async_on_remove(
            bluetooth.async_track_unavailable(
                self.hass, self._on_silent, self._address, connectable=True
            )
        )
        self.async_on_remove(
            bluetooth.async_register_advertisement_callback(
                self.hass, self._on_heard, self._address
            )
        )

    @callback
    def _on_silent(self, _info: bluetooth.BluetoothServiceInfoBleak) -> None:
        # a connected strip does not advertise either
        if not self._strip.busy:
            self._lost(resend=False)

    @callback
    def _lost(self, *, resend: bool) -> None:
        """Nobody knows what the strip shows: say so until it is reached again."""
        self._resend = self._resend or resend
        self._retry_at = self.hass.loop.time() + RETURN_RETRY
        self._attr_available = False
        self.async_write_ha_state()

    @callback
    def _on_heard(self, _info: bluetooth.BluetoothServiceInfoBleak) -> None:
        if self._attr_available or self.hass.loop.time() < self._retry_at:
            return
        if self._returning and not self._returning.done():
            return
        self._returning = self.hass.async_create_background_task(
            self._return(), f"{DOMAIN} return {self._address}"
        )

    async def _return(self) -> None:
        """Give a strip that was away the wanted settings, then show it as available."""
        try:
            # one left off stays as it is, unless it missed the command to go off
            if self._attr_is_on or self._resend:
                await self._apply(force=True)
            else:
                self._attr_available = True
                self.async_write_ha_state()
        except HomeAssistantError as err:
            _LOGGER.debug("%s", err)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._cancel_fade()
        self._commands += 1
        was_on, was_bri = self._attr_is_on, self._attr_brightness
        rgb = kwargs.get(ATTR_RGB_COLOR, self._attr_rgb_color)
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_temp_kelvin = kwargs[ATTR_COLOR_TEMP_KELVIN]
            rgb = _kelvin_rgb(self._attr_color_temp_kelvin)
        elif ATTR_RGB_COLOR in kwargs:
            self._attr_color_mode = ColorMode.RGB
            self._attr_color_temp_kelvin = None
        bri = kwargs.get(ATTR_BRIGHTNESS, self._attr_brightness)
        target = _pct(bri)

        seconds = kwargs.get(ATTR_TRANSITION) or 0
        # a fade starts from the current level, or from 1% when coming up from off
        start = _pct(was_bri) if was_on and kwargs else 1
        ramp = seconds > 0 and start != target
        shown = start if ramp else target

        # optimistic: flip state now; a failed write makes the light unavailable
        self._attr_is_on, self._attr_rgb_color = True, rgb
        self._attr_brightness = max(1, round(shown * 255 / 100)) if ramp else bri
        self.async_write_ha_state()
        # plain "turn on" (no args) always resends everything: state is only assumed
        try:
            await self._apply(force=not kwargs, read=not ramp)
        except BaseException:
            self._attr_brightness = bri  # what to send when the strip is back
            raise
        if ramp:
            self._fade_task = self.hass.async_create_task(
                self._fade(start, target, seconds, then_off=False, restore=bri)
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._cancel_fade()
        self._commands += 1
        seconds = kwargs.get(ATTR_TRANSITION) or 0
        if seconds > 0 and self._attr_is_on:
            # fade down to 1%, then power off; brightness is restored for the next turn-on
            self._fade_task = self.hass.async_create_task(
                self._fade(
                    _pct(self._attr_brightness), 1, seconds,
                    then_off=True, restore=self._attr_brightness,
                )
            )
            return
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._apply(force=True)

    def _cancel_fade(self) -> None:
        if self._fade_task:
            self._fade_task.cancel()
            self._fade_task = None

    async def _fade(self, start: int, end: int, seconds: float, *, then_off: bool, restore: int) -> None:
        """Ramp brightness start% -> end% over `seconds`, one write per step."""
        n = max(1, min(abs(end - start), int(seconds / FADE_MIN_STEP)))
        try:
            for i in range(1, n + 1):
                await asyncio.sleep(seconds / n)
                pct = round(start + (end - start) * i / n)
                await self._strip.apply(Settings(True, self._attr_rgb_color, pct))
                self._attr_brightness = max(1, round(pct * 255 / 100))
                self.async_write_ha_state()
            if then_off:
                await self._strip.apply(Settings(False, self._attr_rgb_color, end))
                self._attr_is_on = False
            self._attr_brightness = restore
            self.async_write_ha_state()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - a fade is best effort
            _LOGGER.warning("%s fade stopped: %r", self._address, err)
            self._attr_is_on = not then_off
            self._attr_brightness = restore
            self._lost(resend=True)
        else:
            self._read_back()

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_fade()
        for task in (self._read_task, self._returning):
            if task:
                task.cancel()
        await self._strip.disconnect()

    def _ble_device(self) -> BLEDevice | None:
        return bluetooth.async_ble_device_from_address(
            self.hass, self._address, connectable=True
        )

    async def _apply(self, *, force: bool, read: bool = True) -> None:
        """Make the strip show the current state, or show the light as unavailable."""
        want = Settings(self._attr_is_on, self._attr_rgb_color, _pct(self._attr_brightness))
        try:
            if not await self._strip.apply(want, force=force or self._resend):
                return  # a newer command carries everything
        except asyncio.CancelledError:  # the caller stopped waiting
            self._lost(resend=True)
            raise
        except Exception as err:
            self._lost(resend=True)
            raise HomeAssistantError(f"{self._address} not reached: {err!r}") from err
        self._resend = False
        if not self._attr_available:
            self._attr_available = True
            self.async_write_ha_state()
        if read:
            self._read_back()

    @callback
    def _read_back(self) -> None:
        """Check in the background what the strip really does after a command."""
        if self._silent or (self._read_task and not self._read_task.done()):
            return
        self._read_task = self.hass.async_create_background_task(
            self._try_update(), f"{DOMAIN} read {self._address}"
        )

    async def _try_update(self) -> None:
        try:
            while True:
                seen = self._commands
                await self.async_update()
                if seen == self._commands:
                    return
        except Exception as err:  # noqa: BLE001 - reading back is best effort
            _LOGGER.debug("%s read failed: %r", self._address, err)

    async def async_update(self) -> None:
        """Read the settings from the strip (homeassistant.update_entity)."""
        seen = self._commands
        state = await self._strip.read()
        self._silent = state is None
        fading = self._fade_task is not None and not self._fade_task.done()
        if state is None or seen != self._commands or fading:
            return  # silent, or told to show something else since
        self._attr_is_on = state.on
        if state.on and state.light_mode:
            if state.rgb != self._attr_rgb_color:
                self._attr_rgb_color = state.rgb
                self._attr_color_mode = ColorMode.RGB
                self._attr_color_temp_kelvin = None
            if state.pct != _pct(self._attr_brightness):
                self._attr_brightness = max(1, round(state.pct * 255 / 100))
        self.async_write_ha_state()

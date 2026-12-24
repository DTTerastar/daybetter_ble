"""One RGB + brightness light per P06C strip.

The strip allows a single BLE connection, so we connect per command and
disconnect right after: the DayBetter phone app keeps working.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)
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
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util.color import color_temperature_to_rgb

from . import DOMAIN, protocol

_LOGGER = logging.getLogger(__name__)
FRAME_GAP = 0.08  # s between different commands (power/mode/color/brightness)
FADE_MIN_STEP = 1.0  # s; at most one brightness write per second during a fade
READY_TIMEOUT = 2.0  # s; how long a fresh link may refuse writes
READY_RETRY = 0.1  # s between tries while it does
WRITE_TIMEOUT = 3.0  # s to wait for the strip to confirm a write
RETURN_RETRY = 10.0  # s between tries to reach a strip that is heard but won't connect
IDLE_DISCONNECT = 8  # s to keep the link open for follow-up commands (disconnect takes ~2.3s)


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
    _attr_assumed_state = True  # writes are confirmed, but no state report is decoded yet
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
        self._lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._idle_cancel = None
        self._fade_task: asyncio.Task | None = None
        self._seq = 0
        self._sent: dict[str, Any] | None = None  # what the strip was last told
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

    async def async_added_to_hass(self) -> None:
        if (last := await self.async_get_last_state()) is not None:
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
        )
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
        if self._client is None and not self._lock.locked():
            self._lost(resend=False)

    @callback
    def _lost(self, *, resend: bool) -> None:
        """Nobody knows what the strip shows: say so until it is reached again."""
        self._sent = None
        self._resend = self._resend or resend
        self._retry_at = self.hass.loop.time() + RETURN_RETRY
        self._attr_available = False
        self.async_write_ha_state()

    @callback
    def _on_heard(self, _info: bluetooth.BluetoothServiceInfoBleak) -> None:
        if self._attr_available or self._returning or self.hass.loop.time() < self._retry_at:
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
        finally:
            self._returning = None

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._cancel_fade()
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
            await self._apply(force=not kwargs)
        except BaseException:
            self._attr_brightness = bri  # what to send when the strip is back
            raise
        if ramp:
            self._fade_task = self.hass.async_create_task(
                self._fade(start, target, seconds, then_off=False, restore=bri)
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._cancel_fade()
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
                await self._send(protocol.brightness(pct))
                if self._sent:
                    self._sent["pct"] = pct
                self._attr_brightness = max(1, round(pct * 255 / 100))
                self.async_write_ha_state()
            if then_off:
                await self._send(protocol.power(False))
                self._sent = {**(self._sent or {}), "on": False}
                self._attr_is_on = False
                self._attr_brightness = restore
                self.async_write_ha_state()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - a fade is best effort
            _LOGGER.warning("%s fade stopped: %s", self._address, err)
            self._attr_is_on = not then_off
            self._attr_brightness = restore
            self._lost(resend=True)

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_fade()
        if self._returning:
            self._returning.cancel()
        await self._disconnect()

    async def _apply(self, *, force: bool) -> None:
        """Latest wins: write what the strip hasn't been told yet, from the *current* wanted state.

        A command that is superseded while waiting for the link is skipped; the newer
        one carries everything (frames are diffed against what was last sent, not
        against the previous command).
        """
        self._seq += 1
        mine = self._seq
        async with self._lock:
            if mine != self._seq:
                return
            on, rgb, pct = self._attr_is_on, self._attr_rgb_color, _pct(self._attr_brightness)
            sent = self._sent or {}
            frames: list[bytes] = []
            if not on:
                frames = protocol.power(False)
            else:
                if force or not sent.get("on"):
                    # power on + light mode (else the strip keeps its built-in scene)
                    frames += protocol.power(True) + protocol.light_mode()
                if force or sent.get("rgb") != rgb or not sent.get("on"):
                    frames += protocol.color(*rgb)
                if force or sent.get("rgb") != rgb or sent.get("pct") != pct or not sent.get("on"):
                    frames += protocol.brightness(pct)
            try:
                await self._send_locked(frames)
            except asyncio.CancelledError:  # the caller stopped waiting
                self._lost(resend=True)
                raise
            except Exception as err:
                self._lost(resend=True)
                raise HomeAssistantError(f"{self._address} not reached: {err!r}") from err
            self._sent = {"on": on, "rgb": rgb, "pct": pct}
            self._resend = False
            if not self._attr_available:
                self._attr_available = True
                self.async_write_ha_state()

    async def _send(self, frames: list[bytes]) -> None:
        async with self._lock:
            await self._send_locked(frames)

    async def _send_locked(self, frames: list[bytes]) -> None:
        if self._idle_cancel:
            self._idle_cancel()
            self._idle_cancel = None
        for attempt in (1, 2):
            try:
                await self._write(frames)
                break
            except Exception as err:  # stale link: the strip drops it on its own
                _LOGGER.debug("%s write failed (%s), attempt %d", self._address, err, attempt)
                await self._drop_client()
                if attempt == 2 or isinstance(
                    err, (BleakNotFoundError, BleakOutOfConnectionSlotsError)
                ):
                    raise
        # ponytail: fixed idle hold; the phone app can't connect for ~8s after a command
        self._idle_cancel = async_call_later(
            self.hass, IDLE_DISCONNECT, self._idle_disconnect
        )

    def _ble_device(self) -> BLEDevice | None:
        return bluetooth.async_ble_device_from_address(
            self.hass, self._address, connectable=True
        )

    async def _write(self, frames: list[bytes]) -> None:
        if self._client is None or not self._client.is_connected:
            device = self._ble_device()
            if device is None:
                raise BleakNotFoundError(f"{self._address} not in Bluetooth range")
            self._client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                self._address,
                disconnected_callback=lambda _c: setattr(self, "_client", None),
                ble_device_callback=lambda: self._ble_device() or device,
            )
        # With cached services the connection is handed over ~0.1 s before BlueZ is
        # ready to write ("Failed to initiate write"). Wait on the same link:
        # reconnecting only starts the same race again.
        ready_by = self.hass.loop.time() + READY_TIMEOUT
        for frame in frames:
            while True:
                client = self._client
                if client is None:
                    raise BleakError("link lost")
                try:
                    # an unanswered write would otherwise block ~30 s; _send_locked reconnects
                    async with asyncio.timeout(WRITE_TIMEOUT):
                        await client.write_gatt_char(
                            protocol.WRITE_UUID, frame, response=True
                        )
                    break
                except BleakError:
                    if not client.is_connected or self.hass.loop.time() >= ready_by:
                        raise
                    await asyncio.sleep(READY_RETRY)
            await asyncio.sleep(FRAME_GAP)

    async def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - already dead is fine
                pass

    async def _idle_disconnect(self, _now: Any) -> None:
        self._idle_cancel = None
        await self._disconnect()

    async def _disconnect(self) -> None:
        async with self._lock:
            await self._drop_client()

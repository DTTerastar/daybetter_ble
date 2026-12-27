"""One P06C strip: connect, send settings, read them back.

A strip accepts a single connection and does not advertise while connected, so the
link is only held for a short while: that lets the DayBetter phone app in.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any, NamedTuple

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)

from . import protocol

_LOGGER = logging.getLogger(__name__)
FRAME_GAP = 0.08  # s between commands
READY_TIMEOUT = 2.0  # s; how long a fresh link may refuse writes
READY_RETRY = 0.1  # s between tries while it does
WRITE_TIMEOUT = 3.0  # s to wait for the strip to confirm a write
REPLY_TIMEOUT = 2.0  # s to wait for an answer to a question; asked twice
IDLE_DISCONNECT = 8.0  # s to keep the link for follow-up commands


class Settings(NamedTuple):
    """What a strip should show."""

    on: bool
    rgb: tuple[int, int, int]
    pct: int


class Strip:
    """A strip. `find` returns its newest BLEDevice, or None while it is out of range."""

    def __init__(self, address: str, find: Callable[[], BLEDevice | None]) -> None:
        self.address = address
        self._find = find
        self._lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._closing: asyncio.Task | None = None
        self._seq = 0
        self._sent: Settings | None = None  # what the strip is known to show
        self._replies: asyncio.Queue[tuple[int, bytes]] | None = None  # set once subscribed
        self._greeted = False  # handshake done on this link

    @property
    def busy(self) -> bool:
        """Connected or working, so not expected to advertise."""
        return self._client is not None or self._lock.locked()

    async def apply(self, want: Settings, *, force: bool = False) -> bool:
        """Send what the strip does not show yet. False if a newer call replaced this one."""
        self._seq += 1
        mine = self._seq
        async with self._lock:
            if mine != self._seq:
                return False
            frames = self._frames(want, None if force else self._sent)
            self._sent = None  # unknown until all of it is confirmed
            await self._use_link(lambda: self._write_all(frames))
            self._sent = want
            return True

    async def read(self) -> protocol.State | None:
        """Ask the strip for its settings. None if it does not answer."""
        async with self._lock:
            state = await self._use_link(self._read)
            _LOGGER.debug("%s reports %s", self.address, state)
            if state is not None:
                # anything but plain light mode needs everything sent again
                plain = state.on and state.light_mode
                self._sent = Settings(True, state.rgb, state.pct) if plain else None
            return state

    async def disconnect(self) -> None:
        """Free the strip for others."""
        self._cancel_idle()
        async with self._lock:
            await self._drop_link()

    @staticmethod
    def _frames(want: Settings, sent: Settings | None) -> list[bytes]:
        if not want.on:
            return protocol.power(False)
        frames: list[bytes] = []
        fresh = sent is None or not sent.on
        if fresh:
            # power on + light mode (else the strip keeps its built-in scene)
            frames += protocol.power(True) + protocol.light_mode()
        recolor = fresh or sent.rgb != want.rgb
        if recolor:
            frames += protocol.color(*want.rgb)
        if recolor or sent.pct != want.pct:
            frames += protocol.brightness(want.pct)
        return frames

    async def _use_link(self, work: Callable[[], Awaitable[Any]]) -> Any:
        """Run work on a connection, once more on a new one if the old one was stale."""
        self._cancel_idle()
        for attempt in (1, 2):
            try:
                await self._connect()
                result = await work()
            except (BleakNotFoundError, BleakOutOfConnectionSlotsError):
                raise  # not reachable: another round would only take longer
            except BaseException as err:
                _LOGGER.debug("%s failed (%r), attempt %d", self.address, err, attempt)
                await self._drop_link()
                if attempt == 2 or not isinstance(err, Exception):
                    raise
            else:
                self._idle = asyncio.get_running_loop().call_later(
                    IDLE_DISCONNECT, self._idle_out
                )
                return result

    async def _connect(self) -> None:
        if self._client is not None and self._client.is_connected:
            return
        if (device := self._find()) is None:
            raise BleakNotFoundError(f"{self.address} not in Bluetooth range")
        self._replies, self._greeted = None, False  # a new link starts from scratch
        self._client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self.address,
            disconnected_callback=self._on_disconnect,
            ble_device_callback=lambda: self._find() or device,
        )

    def _on_disconnect(self, client: BleakClientWithServiceCache) -> None:
        if self._client is client:
            self._client = None

    async def _write_all(self, frames: list[bytes]) -> None:
        for frame in frames:
            await self._write(frame)
            await asyncio.sleep(FRAME_GAP)

    async def _write(self, frame: bytes) -> None:
        await self._when_ready(
            lambda client: client.write_gatt_char(protocol.WRITE_UUID, frame, response=True)
        )

    async def _when_ready(
        self, call: Callable[[BleakClientWithServiceCache], Awaitable[None]]
    ) -> None:
        # With cached services BlueZ hands the link over ~0.1 s before it can write.
        # Wait on the same link: reconnecting only starts the same race again.
        loop = asyncio.get_running_loop()
        ready_by = loop.time() + READY_TIMEOUT
        while True:
            if (client := self._client) is None:
                raise BleakError("link lost")
            try:
                async with asyncio.timeout(WRITE_TIMEOUT):
                    await call(client)
                return
            except BleakError:
                if not client.is_connected or loop.time() >= ready_by:
                    raise
                await asyncio.sleep(READY_RETRY)

    async def _read(self) -> protocol.State | None:
        if not self._greeted and not await self._greet():
            return None
        data = await self._ask(protocol.query_state(), protocol.CMD_STATE)
        return protocol.decode_state(data or b"")

    async def _greet(self) -> bool:
        """Subscribe and do the app's handshake; without it the strip reports nothing."""
        if self._replies is None:
            replies: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue()

            def on_notify(_char: Any, frame: bytearray) -> None:
                _LOGGER.debug("%s sent %s", self.address, frame.hex())
                if reply := protocol.parse(bytes(frame)):
                    replies.put_nowait(reply)

            await self._when_ready(
                lambda client: client.start_notify(protocol.NOTIFY_UUID, on_notify)
            )
            self._replies = replies
        challenge = await self._ask(protocol.hello(), protocol.CMD_HELLO)
        if challenge and len(challenge) >= 7:
            answer = await self._ask(
                protocol.hello_answer(challenge), protocol.CMD_HELLO_ANSWER
            )
            self._greeted = bool(answer and len(answer) >= 6 and answer[5] == 0)
        return self._greeted

    async def _ask(self, frame: bytes, cmd: int) -> bytes | None:
        """Send a question; return the data of its answer, or None if none came."""
        while not self._replies.empty():  # late answers to earlier questions
            self._replies.get_nowait()
        for _ in range(2):
            await self._write(frame)
            try:
                async with asyncio.timeout(REPLY_TIMEOUT):
                    while True:
                        got, data = await self._replies.get()
                        if got == cmd:
                            return data
            except TimeoutError:
                pass
        return None

    def _cancel_idle(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None

    def _idle_out(self) -> None:
        self._idle = None
        self._closing = asyncio.ensure_future(self._close_idle())

    async def _close_idle(self) -> None:
        async with self._lock:
            if self._idle is None:  # not used again while we waited for the lock
                await self._drop_link()

    async def _drop_link(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - already gone is fine
                pass

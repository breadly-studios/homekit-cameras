"""Flood lights in Apple Home, each one an accessory of its own."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pyhap.accessory import Accessory
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_LIGHTBULB, HAP_SERVER_STATUS
from pyhap.delegates import ServiceDelegate
from pyhap.errors import HapStatusError

from .protect import MAX_LEVEL, Light, ProtectError
from .registry import Known

log = logging.getLogger(__name__)

# Sends a change to the console: whether it is on, and its level.
Write = Callable[[bool | None, int | None], Awaitable[None]]


def percent_of(level: int) -> int:
    return round(level * 100 / MAX_LEVEL)


def level_of(percent: int) -> int:
    return max(1, min(round(percent * MAX_LEVEL / 100), MAX_LEVEL))


class LightAccessory(Accessory):  # type: ignore[misc]
    """One light. What it shows comes from the console alone."""

    category = CATEGORY_LIGHTBULB

    def __init__(self, driver: AccessoryDriver, known: Known, write: Write) -> None:
        super().__init__(driver, known.name, aid=known.aid)
        self._write = write
        self._reachable = False
        self._lock = asyncio.Lock()
        # What Apple Home asked for and the console has not been told yet.
        self._on_wish: bool | None = None
        self._level_wish: int | None = None
        self._refused: ProtectError | None = None
        self.set_info_service(
            manufacturer="Ubiquiti",
            model=known.model or "UniFi Protect light",
            serial_number=known.mac or str(known.aid),
            firmware_revision="1.0",
        )
        service = self.add_preload_service("Lightbulb", ["Brightness"] if known.dimmable else None)
        service.delegate = _Switch(self)
        self._on = service.get_characteristic("On")
        self._brightness = None
        if known.dimmable:
            self._brightness = service.configure_char("Brightness", value=100)

    @property
    def available(self) -> bool:
        return self._reachable

    def gone(self) -> None:
        """The console no longer has it, or not under a name that is wanted."""
        self._reachable = False

    def show(self, light: Light, *, reachable: bool) -> None:
        """Bring Apple Home up to date."""
        self._reachable = reachable and light.connected
        if self._lock.locked():
            # A change is on its way. The console reports the result of it.
            return
        self._on.set_value(light.on)
        # The console has a few levels only. Keep the exact figure that was asked
        # for as long as it means the same level.
        if (
            self._brightness is not None
            and light.level is not None
            and level_of(self._brightness.value) != light.level
        ):
            self._brightness.set_value(percent_of(light.level))

    async def change(self, values: Mapping[Any, Any]) -> None:
        """Do what one request of Apple Home asks for."""
        if self._on in values:
            self._on_wish = bool(values[self._on])
        # Apple Home switches the light off as well when it asks for 0 percent.
        if self._brightness is not None and (percent := values.get(self._brightness)):
            self._level_wish = level_of(percent)
        await self._tell()

    async def _tell(self) -> None:
        """Send the latest wish. Older ones of a moving slider are left out."""
        async with self._lock:
            on, level = self._on_wish, self._level_wish
            self._on_wish = self._level_wish = None
            if on is not None or level is not None:
                self._refused = None
                try:
                    await self._write(on, level)
                except ProtectError as err:
                    self._refused = err
                    log.warning("%s: the light did not change: %s", self.display_name, err)
            if self._refused is not None:
                raise HapStatusError(HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE)


class _Switch(ServiceDelegate):  # type: ignore[misc]
    """What HAP-python asks before it takes over new values."""

    def __init__(self, light: LightAccessory) -> None:
        self._light = light

    async def on_set(self, values: Mapping[Any, Any], context: Any) -> None:
        await self._light.change(values)

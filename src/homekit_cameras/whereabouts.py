"""Tells whether a live view goes to a phone at home.

HomeKit does not say so, and a phone on another Wi-Fi asks for the same as one
at home. But from away the video goes to the home hub, which passes it on,
while at home it can go straight to the phone. So a view is only taken for one
at home if its address is on the home network and is not a home hub's.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import Iterable

from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

log = logging.getLogger(__name__)

AIRPLAY = "_airplay._tcp.local."
# Apple TV and HomePod; other devices with AirPlay are no home hubs.
HUB_MODELS = ("AppleTV", "AudioAccessory")
LOOKUP_TIMEOUT_MS = 3000
LOOKUP_RETRY = 30.0
# A device that has not said what it is after so many tries is no reason any more
# to be careful with every view. It is still asked now and then.
LOOKUP_TRIES = 6
LATE_RETRY = 600.0
# Far more than any home has. The others have to wait, and then nothing is sure.
MAX_DEVICES = 128
MAX_WAITING = 1024
MAX_ADDRESSES = 32
# A home hub that was switched off this long ago is forgotten.
HUB_MEMORY = 30 * 86400.0

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def network_of(address: str) -> Network:
    """Return the usual size of a home network around the server's address."""
    ip = ipaddress.ip_address(address)
    return ipaddress.ip_network(f"{ip}/{24 if ip.version == 4 else 64}", strict=False)


class Whereabouts:
    """Knows the home hubs and the home network."""

    def __init__(self, hubs: Iterable[str], networks: Iterable[Network]) -> None:
        self._configured = frozenset(hubs)
        self._networks = tuple(networks)
        self._found: dict[str, frozenset[str]] = {}
        self._browser: AsyncServiceBrowser | None = None
        # Devices with AirPlay that have not said yet what they are.
        self._unknown: set[str] = set()
        # The questions that are still open.
        self._lookups: dict[str, asyncio.Task[None]] = {}
        # When a home hub disappeared.
        self._gone: dict[str, float] = {}
        self._waiting: dict[str, None] = {}
        # Whether there were even more, so that a home hub may be missing.
        self._incomplete = False

    @property
    def hubs(self) -> frozenset[str]:
        now = time.monotonic()
        for name in [name for name, since in self._gone.items() if now - since > HUB_MEMORY]:
            self._found.pop(name, None)
            del self._gone[name]
        return self._configured.union(*self._found.values())

    def not_at_home(self, address: str) -> str:
        """Return why a view to this address may be one from away, or nothing."""
        ip = ipaddress.ip_address(address)
        if address in self.hubs:
            return "through the home hub"
        if not any(ip in network for network in self._networks):
            return "not on the home network"
        if not self.hubs:
            return "no home hub found, so unsure"
        if self._waiting or self._incomplete:
            return "too many devices to know all home hubs"
        if self._unknown:
            return "a device on the network may be a home hub"
        if ip.version == 6:
            # Devices change these addresses, so it may be a hub all the same.
            return "unsure about the address"
        return ""

    def watch(self, zeroconf: AsyncZeroconf) -> None:
        """Look for home hubs from now on."""
        self._browser = AsyncServiceBrowser(
            zeroconf.zeroconf, AIRPLAY, handlers=[self._service_changed]
        )

    def _service_changed(
        self, zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange
    ) -> None:
        self._unknown.discard(name)
        self._waiting.pop(name, None)
        if (running := self._lookups.pop(name, None)) is not None:
            running.cancel()
        if state_change is ServiceStateChange.Removed:
            # A home hub that is gone stays known, which is the safe side.
            if name in self._found:
                self._gone[name] = time.monotonic()
        elif len(self._waiting) < MAX_WAITING:
            self._gone.pop(name, None)
            self._waiting[name] = None
        elif not self._incomplete:
            self._incomplete = True
            log.warning("Too many devices with AirPlay, so every view counts as one from away")
        self._look_at_waiting(zeroconf)

    def _look_at_waiting(self, zeroconf: Zeroconf) -> None:
        for name in list(self._waiting):
            known = self._found.keys() | self._lookups.keys()
            if name not in known and len(known) >= MAX_DEVICES:
                break
            del self._waiting[name]
            self._unknown.add(name)
            self._lookups[name] = asyncio.create_task(self._look_up(zeroconf, name))

    async def _look_up(self, zeroconf: Zeroconf, name: str) -> None:
        info = AsyncServiceInfo(AIRPLAY, name)
        tries = 1
        while not await info.async_request(zeroconf, LOOKUP_TIMEOUT_MS):
            pause = LOOKUP_RETRY
            if tries >= LOOKUP_TRIES:
                if name in self._unknown:
                    log.info("A device with AirPlay does not answer, so it counts as no home hub")
                self._unknown.discard(name)
                # A minute at first, as one that has just started may still answer.
                pause = min(LATE_RETRY, 60.0 * (tries - LOOKUP_TRIES + 1))
            await asyncio.sleep(pause)
            tries += 1
        self._unknown.discard(name)
        del self._lookups[name]
        model = (info.properties.get(b"model") or b"").decode(errors="replace")
        if model.startswith(HUB_MODELS):
            if name not in self._found:
                log.info("Found a possible home hub (%.40r)", model)
            self._found[name] = frozenset(info.parsed_addresses(IPVersion.All)[:MAX_ADDRESSES])
        self._look_at_waiting(zeroconf)

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.async_cancel()
        lookups = list(self._lookups.values())
        for task in lookups:
            task.cancel()
        await asyncio.gather(*lookups, return_exceptions=True)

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
from collections.abc import Iterable

from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

log = logging.getLogger(__name__)

AIRPLAY = "_airplay._tcp.local."
# Apple TV and HomePod; other devices with AirPlay are no home hubs.
HUB_MODELS = ("AppleTV", "AudioAccessory")
LOOKUP_TIMEOUT_MS = 3000
LOOKUP_RETRY = 30.0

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
        self._unknown: dict[str, asyncio.Task[None]] = {}
        self._lookups: set[asyncio.Task[None]] = set()

    @property
    def hubs(self) -> frozenset[str]:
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
        if (running := self._unknown.pop(name, None)) is not None:
            running.cancel()
        # A home hub that is gone stays known, which is the safe side.
        if state_change is not ServiceStateChange.Removed:
            task = asyncio.create_task(self._look_up(zeroconf, name))
            self._lookups.add(task)
            task.add_done_callback(self._lookups.discard)
            self._unknown[name] = task

    async def _look_up(self, zeroconf: Zeroconf, name: str) -> None:
        info = AsyncServiceInfo(AIRPLAY, name)
        while not await info.async_request(zeroconf, LOOKUP_TIMEOUT_MS):
            await asyncio.sleep(LOOKUP_RETRY)
        del self._unknown[name]
        model = (info.properties.get(b"model") or b"").decode(errors="replace")
        if model.startswith(HUB_MODELS):
            if name not in self._found:
                log.info("Found a possible home hub (%s)", model)
            self._found[name] = frozenset(info.parsed_addresses(IPVersion.All))

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.async_cancel()
        for task in list(self._lookups):
            task.cancel()
        await asyncio.gather(*self._lookups, return_exceptions=True)

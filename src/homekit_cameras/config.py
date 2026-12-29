"""Settings, read from environment variables."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .tls import normalize_fingerprint
from .whereabouts import Network

QUALITIES = ("high", "medium", "low")
# HAP-python adds 7 characters to the name on the network, which takes at most 63.
MAX_NAME = 56
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


class ConfigError(ValueError):
    """A setting is missing or not usable."""


def network_name(name: str) -> str:
    """Return what HAP-python makes of a name on the network."""
    return re.sub(r"[^A-Za-z0-9-]+", " ", name).strip(" -")


@dataclass(frozen=True)
class Config:
    unvr_host: str
    api_key: str = field(repr=False)
    unvr_port: int = 443
    unvr_stream_port: int = 7441
    cert_fingerprint: str | None = None
    stream_cert_fingerprint: str | None = None
    create_streams: bool = True
    qualities: tuple[str, ...] = QUALITIES
    recording: bool = False
    low_cpu: bool = False
    # Keep every camera's stream open, so that views start at once.
    instant_start: bool = False
    # Offer these in Apple Home.
    talk: bool = False
    lights: bool = False
    max_kbps: int = 8000
    # Zero keeps to what Apple Home asks for.
    remote_kbps: int = 0
    home_hubs: frozenset[str] = frozenset()
    home_networks: tuple[Network, ...] = ()
    exclude_cameras: frozenset[str] = frozenset()
    doorbell_cameras: frozenset[str] = frozenset()
    homekit_port: int = 51850
    homekit_name: str = "Cameras"
    homekit_address: str | None = None
    advertise: bool = True
    status_host: str = "0.0.0.0"  # noqa: S104 - the page is meant for the LAN
    status_port: int = 8583
    data_path: Path = Path("/data")
    log_level: str = "INFO"

    def excludes(self, camera_id: str, name: str) -> bool:
        return bool({camera_id.casefold(), name.casefold()} & self.exclude_cameras)

    def is_doorbell(self, camera_id: str, name: str) -> bool:
        return bool({camera_id.casefold(), name.casefold()} & self.doorbell_cameras)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        """Read the settings; empty values count as not set."""
        values = {k: v.strip() for k, v in env.items() if v.strip()}

        def required(name: str) -> str:
            if name not in values:
                raise ConfigError(f"{name} is not set")
            return values[name]

        def number(name: str, default: int, low: int, high: int) -> int:
            raw = values.get(name, str(default))
            if not raw.isdecimal() or not low <= int(raw) <= high:
                raise ConfigError(f"{name} must be a number from {low} to {high}, not {raw!r}")
            return int(raw)

        def port(name: str, default: int) -> int:
            return number(name, default, 1, 65535)

        def flag(name: str, default: bool) -> bool:
            raw = values.get(name, str(default)).lower()
            if raw not in ("true", "false"):
                raise ConfigError(f"{name} must be true or false, not {raw!r}")
            return raw == "true"

        def names(name: str) -> frozenset[str]:
            parts = values.get(name, "").split(",")
            return frozenset(p.strip().casefold() for p in parts if p.strip())

        def addresses[T](name: str, read: Callable[[str], T]) -> tuple[T, ...]:
            try:
                return tuple(read(part) for part in sorted(names(name)))
            except ValueError as err:
                raise ConfigError(f"{name}: {err}") from err

        def fingerprint(name: str) -> str | None:
            if name not in values:
                return None
            try:
                return normalize_fingerprint(values[name])
            except ValueError as err:
                raise ConfigError(f"{name}: {err}") from err

        host = required("UNVR_HOST")
        if "/" in host or "@" in host or any(c.isspace() for c in host):
            raise ConfigError("UNVR_HOST must be a host name or address without https://")

        api_key = required("UNVR_API_KEY")
        if not all("!" <= c <= "~" for c in api_key):
            raise ConfigError("UNVR_API_KEY has a character that cannot be part of a key")

        wanted = names("STREAM_QUALITIES") or frozenset(QUALITIES)
        if unknown := wanted - set(QUALITIES):
            raise ConfigError(f"STREAM_QUALITIES has unknown values: {', '.join(sorted(unknown))}")

        level = values.get("LOG_LEVEL", "INFO").upper()
        if level not in LOG_LEVELS:
            raise ConfigError(f"LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}")

        name, advertise = values.get("HOMEKIT_NAME", "Cameras"), flag("HOMEKIT_ADVERTISE", True)
        if advertise and len(network_name(name)) > MAX_NAME:
            raise ConfigError(f"HOMEKIT_NAME must have at most {MAX_NAME} characters")

        address = values.get("HOMEKIT_ADDRESS")
        if address is not None:
            try:
                ipaddress.ip_address(address)
            except ValueError as err:
                raise ConfigError(
                    f"HOMEKIT_ADDRESS must be an IP address like 192.0.2.1, not {address!r}"
                ) from err

        cert = fingerprint("UNVR_CERT_FINGERPRINT")
        return cls(
            unvr_host=host.strip("[]"),
            api_key=api_key,
            unvr_port=port("UNVR_PORT", 443),
            unvr_stream_port=port("UNVR_STREAM_PORT", 7441),
            cert_fingerprint=cert,
            stream_cert_fingerprint=fingerprint("UNVR_STREAM_CERT_FINGERPRINT") or cert,
            create_streams=flag("CREATE_STREAMS", True),
            qualities=tuple(q for q in QUALITIES if q in wanted),
            recording=flag("HOMEKIT_RECORDING", False),
            low_cpu=flag("LOW_CPU", False),
            instant_start=flag("INSTANT_START", False),
            talk=flag("TWO_WAY_TALK", False),
            lights=flag("LIGHTS", False),
            max_kbps=number("MAX_BITRATE_KBPS", 8000, 500, 20000),
            remote_kbps=number("REMOTE_BITRATE_KBPS", 0, 0, 20000),
            home_hubs=frozenset(str(ip) for ip in addresses("HOME_HUBS", ipaddress.ip_address)),
            home_networks=addresses("HOME_NETWORKS", ipaddress.ip_network),
            exclude_cameras=names("EXCLUDE_CAMERAS"),
            doorbell_cameras=names("DOORBELL_CAMERAS"),
            homekit_port=port("HOMEKIT_PORT", 51850),
            homekit_name=name,
            homekit_address=address,
            advertise=advertise,
            status_host=values.get("STATUS_HOST", "0.0.0.0"),  # noqa: S104
            status_port=port("STATUS_PORT", 8583),
            data_path=Path(values.get("DATA_PATH", "/data")),
            log_level=level,
        )

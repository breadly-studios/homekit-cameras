from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from pyhap.mdns import AccessoryMDNSServiceInfo

from homekit_cameras.config import MAX_NAME, Config, ConfigError, network_name

GOOD = {"UNVR_HOST": "unvr.example.lan", "UNVR_API_KEY": "secret"}


def test_defaults() -> None:
    config = Config.from_env(GOOD | {"UNVR_CERT_FINGERPRINT": "", "HOMEKIT_ADDRESS": " "})
    assert config.unvr_port == 443
    assert config.unvr_stream_port == 7441
    assert config.qualities == ("high", "medium", "low")
    assert config.cert_fingerprint is None
    assert config.homekit_address is None
    assert not config.recording
    assert config.remote_kbps == 0
    assert not config.instant_start


def test_addresses() -> None:
    config = Config.from_env(
        GOOD | {"HOME_HUBS": "192.0.2.9, 2001:DB8::9", "HOME_NETWORKS": "192.0.2.0/24"}
    )
    assert config.home_hubs == {"192.0.2.9", "2001:db8::9"}
    assert [str(n) for n in config.home_networks] == ["192.0.2.0/24"]


def test_the_key_is_not_in_the_repr() -> None:
    assert "secret" not in repr(Config.from_env(GOOD))


def test_one_fingerprint_counts_for_both_ports() -> None:
    config = Config.from_env(GOOD | {"UNVR_CERT_FINGERPRINT": "AB:" * 31 + "AB"})
    assert config.stream_cert_fingerprint == config.cert_fingerprint == "ab" * 32


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("UNVR_HOST", ""),
        ("UNVR_HOST", "https://unvr"),
        ("UNVR_API_KEY", ""),
        ("UNVR_API_KEY", "abc…"),
        ("MAX_BITRATE_KBPS", "100"),
        ("UNVR_API_KEY", "abc\ndef"),
        ("UNVR_PORT", "0"),
        ("STATUS_PORT", "http"),
        ("CREATE_STREAMS", "maybe"),
        ("STREAM_QUALITIES", "high,best"),
        ("UNVR_CERT_FINGERPRINT", "abc"),
        ("LOG_LEVEL", "LOUD"),
        ("HOME_HUBS", "tv.example"),
        ("HOME_NETWORKS", "192.0.2.5/24"),
        ("REMOTE_BITRATE_KBPS", "-1"),
        ("HOMEKIT_NAME", "n" * 57),
        ("HOMEKIT_ADDRESS", "server.lan"),
        ("HOMEKIT_ADDRESS", "192.0.2.1/24"),
        ("INSTANT_START", "1"),
    ],
)
def test_bad_values(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        Config.from_env(GOOD | {name: value})


@pytest.mark.parametrize(
    "name",
    ["n" * 56, "Tür & Tor", "ü" * 100, "日" * 100, "...", " -a-" * 14, "x" + "é" * 80 + "y"],
)
def test_a_name_that_works_is_taken_as_it_is(name: str) -> None:
    assert Config.from_env(GOOD | {"HOMEKIT_NAME": name}).homekit_name == name.strip()


@pytest.mark.parametrize("name", ["n" * 56, "n" * 57, "Tür & Tor", "...", "-a- ", "a_b--c 日 d"])
def test_the_length_counts_as_the_library_counts_it(name: str) -> None:
    state = SimpleNamespace(
        address="192.0.2.1",
        addresses=["192.0.2.1"],
        port=1,
        mac="AA:BB:CC:DD:EE:FF",
        setup_id="ABCD",
        config_version=1,
        paired=False,
    )
    accessory = SimpleNamespace(display_name=name, category=2)
    works = len(network_name(name)) <= MAX_NAME
    try:
        info = AccessoryMDNSServiceInfo(cast(Any, accessory), cast(Any, state))
        assert works
        assert info.name.startswith(network_name(name))
    except Exception as err:
        assert not works, err


def test_without_a_name_on_the_network_any_length_works() -> None:
    env = GOOD | {"HOMEKIT_NAME": "n" * 64, "HOMEKIT_ADVERTISE": "false"}
    assert Config.from_env(env).homekit_name == "n" * 64

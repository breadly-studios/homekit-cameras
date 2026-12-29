"""The message for a data folder that cannot be used."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from homekit_cameras import datafolder


@pytest.fixture
def refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests may run as root, which may write everywhere."""
    monkeypatch.setattr(os, "access", lambda path, mode: False)


def as_user(monkeypatch: pytest.MonkeyPatch, uid: int) -> None:
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "getgid", lambda: uid)


def message(folder: Path, on_host: str | None) -> str:
    text = datafolder.problem(folder, {} if on_host is None else {"HOST_DATA_PATH": on_host})
    assert text is not None
    assert f"The data folder {folder} is not writable for user {os.getuid()}." in text
    return text


def test_a_good_folder_is_no_problem(tmp_path: Path) -> None:
    assert datafolder.problem(tmp_path, {}) is None


@pytest.mark.usefixtures("refused")
def test_another_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path.chmod(0o755)
    owner = tmp_path.stat()
    as_user(monkeypatch, owner.st_uid + 1000)
    text = message(tmp_path, "/example/my data/homekit-cameras")
    assert "On the server it is /example/my data/homekit-cameras " in text
    assert f"It belongs to {owner.st_uid}:{owner.st_gid} with mode 755." in text
    wanted = owner.st_uid + 1000
    assert f"sudo chown {wanted}:{wanted} '/example/my data/homekit-cameras'" in text


@pytest.mark.usefixtures("refused")
@pytest.mark.parametrize("extra", ["", "/"])
def test_the_app_folder_given_as_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    as_user(monkeypatch, tmp_path.stat().st_uid + 1000)
    text = message(tmp_path, f"/example/homekit-cameras{extra}/homekit-cameras")
    assert "Set DATA_DIR=/example and update the stack" in text
    assert "chown" not in text


@pytest.mark.usefixtures("refused")
def test_the_owner_may_not_write(tmp_path: Path) -> None:
    tmp_path.chmod(0o555)
    assert "sudo chmod u+rwx /example/homekit-cameras" in message(
        tmp_path, "/example/homekit-cameras"
    )
    tmp_path.chmod(0o755)


@pytest.mark.usefixtures("refused")
def test_right_owner_and_mode_but_still_refused(tmp_path: Path) -> None:
    tmp_path.chmod(0o755)
    text = message(tmp_path, "/example/homekit-cameras")
    assert "read-only" in text
    assert "chown" not in text


@pytest.mark.usefixtures("refused")
def test_without_compose_and_without_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(monkeypatch, tmp_path.stat().st_uid + 1000)
    assert "<the folder on the server>" in message(tmp_path, None)
    assert "cannot be looked at" in message(tmp_path / "missing", None)

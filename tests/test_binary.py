"""Tests for finding and downloading the rclone binary."""

import hashlib
import io
from pathlib import Path
from unittest.mock import patch
import zipfile

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.rclone_backup import binary
from custom_components.rclone_backup.binary import (
    RCLONE_VERSION,
    RcloneBinaryError,
    async_get_rclone_binary,
    managed_binary_path,
    rclone_arch,
)

URL = binary.DOWNLOAD_URL.format(version=RCLONE_VERSION, arch="amd64")


def release_zip(member: str = f"rclone-v{RCLONE_VERSION}-linux-amd64/rclone") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(member, b"#!/bin/sh\necho rclone\n")
    return buffer.getvalue()


@pytest.fixture
def amd64():
    with patch.object(binary, "rclone_arch", return_value="amd64"):
        yield


async def test_configured_path(hass: HomeAssistant, tmp_path: Path) -> None:
    path = tmp_path / "rclone"
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)

    assert await async_get_rclone_binary(hass, str(path)) == str(path)


async def test_configured_path_not_executable(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    path = tmp_path / "rclone"
    path.write_text("not a program")
    path.chmod(0o644)

    with pytest.raises(RcloneBinaryError):
        await async_get_rclone_binary(hass, str(path))


@pytest.mark.usefixtures("amd64")
async def test_download(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    data = release_zip()
    aioclient_mock.get(URL, content=data)
    stale = managed_binary_path(hass, "amd64").with_name("rclone-v1.0.0")
    stale.parent.mkdir(parents=True)
    stale.write_text("old")

    with patch.dict(binary.RCLONE_SHA256, {"amd64": hashlib.sha256(data).hexdigest()}):
        path = await async_get_rclone_binary(hass)

    installed = Path(path)
    assert installed == managed_binary_path(hass, "amd64")
    assert installed.read_bytes() == b"#!/bin/sh\necho rclone\n"
    assert installed.stat().st_mode & 0o111
    assert not stale.exists()

    # Already there, so no second download.
    assert await async_get_rclone_binary(hass) == path
    assert aioclient_mock.call_count == 1


@pytest.mark.usefixtures("amd64")
async def test_checksum_mismatch(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(URL, content=release_zip())

    with pytest.raises(RcloneBinaryError, match="Checksum mismatch"):
        await async_get_rclone_binary(hass)
    assert not managed_binary_path(hass, "amd64").exists()


@pytest.mark.usefixtures("amd64")
async def test_unexpected_layout(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    data = release_zip(member="something-else/rclone")
    aioclient_mock.get(URL, content=data)

    with (
        patch.dict(binary.RCLONE_SHA256, {"amd64": hashlib.sha256(data).hexdigest()}),
        pytest.raises(RcloneBinaryError, match="layout"),
    ):
        await async_get_rclone_binary(hass)
    assert not list(managed_binary_path(hass, "amd64").parent.iterdir())


@pytest.mark.usefixtures("amd64")
async def test_download_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(URL, status=404)

    with pytest.raises(RcloneBinaryError, match="Could not download"):
        await async_get_rclone_binary(hass)


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Linux", "x86_64", "amd64"),
        ("Linux", "aarch64", "arm64"),
        ("Linux", "armv7l", "arm-v7"),
    ],
)
async def test_arch(system: str, machine: str, expected: str) -> None:
    with (
        patch.object(binary.platform, "system", return_value=system),
        patch.object(binary.platform, "machine", return_value=machine),
    ):
        assert rclone_arch() == expected


@pytest.mark.parametrize(
    ("system", "machine"), [("Darwin", "arm64"), ("Linux", "riscv64")]
)
async def test_arch_unsupported(system: str, machine: str) -> None:
    with (
        patch.object(binary.platform, "system", return_value=system),
        patch.object(binary.platform, "machine", return_value=machine),
        pytest.raises(RcloneBinaryError),
    ):
        rclone_arch()


@pytest.mark.usefixtures("amd64")
async def test_binary_for_another_cpu_replaced(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    # A config folder restored onto a machine with a different CPU.
    data = release_zip()
    aioclient_mock.get(URL, content=data)
    other = managed_binary_path(hass, "arm64")
    other.parent.mkdir(parents=True)
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)

    with patch.dict(binary.RCLONE_SHA256, {"amd64": hashlib.sha256(data).hexdigest()}):
        path = await async_get_rclone_binary(hass)

    assert path == str(managed_binary_path(hass, "amd64"))
    assert aioclient_mock.call_count == 1
    assert not other.exists()

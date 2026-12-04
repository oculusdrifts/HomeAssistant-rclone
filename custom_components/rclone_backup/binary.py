"""Locate or download the rclone binary."""

import asyncio
import hashlib
import io
import logging
import os
from pathlib import Path
import platform
import shutil
import zipfile

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, working_dir

_LOGGER = logging.getLogger(__name__)

RCLONE_VERSION = "1.76.0"

# From the SHA256SUMS file published with the release. Bump these together
# with RCLONE_VERSION.
RCLONE_SHA256 = {
    "amd64": "b00f00b3266c3764413afe599d3ec316f6f43b3e0ea8a0bc1d186d2133e46df7",
    "arm64": "ee169016675e23a69d77240565133ff7dbc9b33d16fa8f7053d4af39f1eaeb78",
    "arm-v7": "090e1e2ce0f2a27c6c5ad5b2a2f7bbf7570933f3523e8bf83cb25ee50115f885",
}

DOWNLOAD_URL = (
    "https://github.com/rclone/rclone/releases/download/"
    "v{version}/rclone-v{version}-linux-{arch}.zip"
)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=600)

_MACHINE_TO_ARCH = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv7l": "arm-v7",
}

_DOWNLOAD_LOCK: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}.download_lock")


class RcloneBinaryError(Exception):
    """No usable rclone binary."""

    def __init__(self, message: str, *, permanent: bool = True) -> None:
        """Store whether trying again later could help."""
        super().__init__(message)
        self.permanent = permanent


def rclone_arch() -> str:
    """Return rclone's name for this machine's architecture."""
    system = platform.system()
    if system != "Linux":
        raise RcloneBinaryError(
            f"rclone can only be downloaded automatically on Linux, not {system}. "
            "Set the path to an rclone binary instead."
        )
    machine = platform.machine().lower()
    if (arch := _MACHINE_TO_ARCH.get(machine)) is None:
        raise RcloneBinaryError(f"No rclone download for the {machine} architecture")
    return arch


def managed_binary_path(hass: HomeAssistant, arch: str) -> Path:
    """Return where the downloaded binary is kept."""
    # The architecture is in the name, so a config folder copied to a
    # different machine doesn't run a binary built for another CPU.
    return working_dir(hass) / "bin" / f"rclone-v{RCLONE_VERSION}-{arch}"


async def async_get_rclone_binary(
    hass: HomeAssistant, configured_path: str | None = None
) -> str:
    """Return the path of an rclone binary, downloading it on first use."""
    if configured_path:
        if not await hass.async_add_executor_job(_is_executable, configured_path):
            raise RcloneBinaryError(f"{configured_path} is not an executable file")
        return configured_path

    arch = rclone_arch()
    target = managed_binary_path(hass, arch)
    lock = hass.data.setdefault(_DOWNLOAD_LOCK, asyncio.Lock())
    async with lock:
        if await hass.async_add_executor_job(_is_executable, str(target)):
            return str(target)

        url = DOWNLOAD_URL.format(version=RCLONE_VERSION, arch=arch)
        _LOGGER.info("Downloading rclone %s for %s", RCLONE_VERSION, arch)
        session = async_get_clientsession(hass)
        try:
            async with session.get(url, timeout=DOWNLOAD_TIMEOUT) as response:
                response.raise_for_status()
                data = await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise RcloneBinaryError(
                f"Could not download rclone: {err}", permanent=False
            ) from err

        await hass.async_add_executor_job(_install, data, arch, target)
    return str(target)


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _install(data: bytes, arch: str, target: Path) -> None:
    digest = hashlib.sha256(data).hexdigest()
    if digest != RCLONE_SHA256[arch]:
        raise RcloneBinaryError(
            f"Checksum mismatch for rclone {RCLONE_VERSION} ({arch}): got {digest}"
        )

    member = f"rclone-v{RCLONE_VERSION}-linux-{arch}/rclone"
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        with (
            zipfile.ZipFile(io.BytesIO(data)) as archive,
            archive.open(member) as source,
            partial.open("wb") as dest,
        ):
            shutil.copyfileobj(source, dest)
    except (zipfile.BadZipFile, KeyError) as err:
        partial.unlink(missing_ok=True)
        raise RcloneBinaryError(f"Unexpected rclone archive layout: {err}") from err
    partial.chmod(0o755)
    os.replace(partial, target)

    # Drop binaries left behind by earlier releases of this integration.
    for old in target.parent.glob("rclone-v*"):
        if old != target:
            old.unlink(missing_ok=True)

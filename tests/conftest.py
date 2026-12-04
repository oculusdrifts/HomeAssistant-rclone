"""Fixtures for rclone Backup tests.

Most tests run the real rclone binary against its local backend, pointed at a
temporary directory. They're skipped if rclone isn't on PATH.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
import re
import shutil

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rclone_backup.const import (
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    DOMAIN,
)

LOCAL_CONFIG = "[local]\ntype = local\n"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Allow custom integrations to load in every test."""


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Give each test its own config directory."""
    path = tmp_path / "config"
    path.mkdir()
    hass.config.config_dir = str(path)
    return path


@pytest.fixture
def rclone_binary() -> str:
    """Return the path of the rclone on PATH."""
    if (binary := shutil.which("rclone")) is None:
        pytest.skip("rclone is not on PATH")
    return binary


@pytest.fixture
def remote_dir(tmp_path: Path) -> Path:
    """Return the directory the local remote writes backups to."""
    return tmp_path / "remote"


@pytest.fixture
def config_entry(rclone_binary: str, remote_dir: Path) -> MockConfigEntry:
    """Return a config entry for a local remote."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"local:{remote_dir}",
        data={
            CONF_RCLONE_CONFIG: LOCAL_CONFIG,
            CONF_REMOTE: "local",
            CONF_PATH: str(remote_dir),
            CONF_RCLONE_PATH: rclone_binary,
        },
    )


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Set up the integration with the local remote."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


@dataclass
class WebDav:
    """A WebDAV server run by rclone, with user u and password "right"."""

    url: str
    root: Path
    obscured: dict[str, str]

    def config(self, password: str = "right") -> str:
        """Return rclone config for the server using the given password."""
        return (
            f"[dav]\ntype = webdav\nurl = {self.url}\nvendor = other\n"
            f"user = u\npass = {self.obscured[password]}\n"
        )


async def _obscure(rclone_binary: str, password: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        rclone_binary, "obscure", password, stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await proc.communicate()
    return stdout.decode().strip()


@pytest.fixture
async def webdav(rclone_binary: str, tmp_path: Path) -> AsyncIterator[WebDav]:
    """Serve a folder over WebDAV with a password, for credential tests."""
    root = tmp_path / "webdav"
    root.mkdir()
    # Port 0 lets the system pick one; rclone logs the address it got.
    proc = await asyncio.create_subprocess_exec(
        rclone_binary,
        "serve",
        "webdav",
        str(root),
        "--addr",
        "127.0.0.1:0",
        "--user",
        "u",
        "--pass",
        "right",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stderr is not None
    url = None
    async with asyncio.timeout(10):
        while url is None:
            line = (await proc.stderr.readline()).decode()
            assert line, "rclone serve webdav exited"
            if match := re.search(r"started on \[(http://[^\]]+?)/?\]", line):
                url = match.group(1)
    obscured = {
        password: await _obscure(rclone_binary, password)
        for password in ("right", "wrong")
    }
    try:
        yield WebDav(url, root, obscured)
    finally:
        proc.kill()
        await proc.wait()

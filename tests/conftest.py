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

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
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


def server_host_key(sftp_root: Path) -> str:
    """Return the ed25519 host key of the sftp_server fixture's server."""
    pub = sftp_root.parent / "sftp-cache" / "serve-sftp" / "id_ed25519.pub"
    return " ".join(pub.read_text().split()[:2])


def other_host_key() -> str:
    """Return an ed25519 host key that no test server has."""
    key = Ed25519PrivateKey.generate().public_key()
    return key.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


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


async def _serve(
    rclone_binary: str, kind: str, root: Path, *args: str
) -> tuple[asyncio.subprocess.Process, str]:
    """Start `rclone serve <kind>` on a free port and return it and its address."""
    # Port 0 lets the system pick one; rclone logs the address it got.
    proc = await asyncio.create_subprocess_exec(
        rclone_binary,
        "serve",
        kind,
        str(root),
        "--addr",
        "127.0.0.1:0",
        "--cache-dir",
        str(root.parent / f"{kind}-cache"),
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stderr is not None
    async with asyncio.timeout(10):
        while True:
            line = (await proc.stderr.readline()).decode()
            assert line, f"rclone serve {kind} exited"
            if match := re.search(
                r"(?:on|listening on) \[?(?:http://)?([\d.]+:\d+)", line
            ):
                return proc, match.group(1)


@pytest.fixture
async def webdav(rclone_binary: str, tmp_path: Path) -> AsyncIterator[WebDav]:
    """Serve a folder over WebDAV with a password, for credential tests."""
    root = tmp_path / "webdav"
    root.mkdir()
    proc, address = await _serve(
        rclone_binary, "webdav", root, "--user", "u", "--pass", "right"
    )
    obscured = {
        password: await _obscure(rclone_binary, password)
        for password in ("right", "wrong")
    }
    try:
        yield WebDav(f"http://{address}", root, obscured)
    finally:
        proc.kill()
        await proc.wait()


@pytest.fixture
async def sftp_server(
    rclone_binary: str, tmp_path: Path
) -> AsyncIterator[tuple[str, Path]]:
    """Serve a folder over SFTP for user u, password "right"."""
    root = tmp_path / "sftp"
    root.mkdir()
    proc, address = await _serve(
        rclone_binary, "sftp", root, "--user", "u", "--pass", "right"
    )
    try:
        yield address, root
    finally:
        proc.kill()
        await proc.wait()


@pytest.fixture
async def s3_server(
    rclone_binary: str, tmp_path: Path
) -> AsyncIterator[tuple[str, Path]]:
    """Serve a folder as S3 with access key GOODKEY and secret GOODSECRET."""
    root = tmp_path / "s3"
    root.mkdir()
    proc, address = await _serve(
        rclone_binary, "s3", root, "--auth-key", "GOODKEY,GOODSECRET"
    )
    try:
        yield f"http://{address}", root
    finally:
        proc.kill()
        await proc.wait()

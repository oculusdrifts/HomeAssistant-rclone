"""Fixtures for rclone Backup tests.

Most tests run the real rclone binary against its local backend, pointed at a
temporary directory. They're skipped if rclone isn't on PATH.
"""

from pathlib import Path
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

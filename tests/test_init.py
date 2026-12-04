"""Tests for setting up and removing config entries."""

from pathlib import Path
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rclone_backup.binary import RcloneBinaryError
from custom_components.rclone_backup.const import CONF_RCLONE_CONFIG, DOMAIN

from .test_rclone import NEW_TOKEN, OLD_TOKEN


def config_copy(config_dir: Path, entry: MockConfigEntry) -> Path:
    return config_dir / ".cache" / DOMAIN / "config" / f"{entry.entry_id}.conf"


async def test_setup_and_remove(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    remote_dir: Path,
    config_dir: Path,
) -> None:
    assert setup_entry.state is ConfigEntryState.LOADED
    assert remote_dir.is_dir()
    copy = config_copy(config_dir, setup_entry)
    assert copy.read_text() == setup_entry.data[CONF_RCLONE_CONFIG]

    assert await hass.config_entries.async_remove(setup_entry.entry_id)
    await hass.async_block_till_done()
    assert not copy.exists()


async def test_refreshed_config_is_stored(
    hass: HomeAssistant, setup_entry: MockConfigEntry, config_dir: Path
) -> None:
    updated = setup_entry.data[CONF_RCLONE_CONFIG] + "nounc = true\n"
    config_copy(config_dir, setup_entry).write_text(updated)

    await setup_entry.runtime_data.list_files()

    assert setup_entry.data[CONF_RCLONE_CONFIG] == updated


async def test_retry_when_remote_unreachable(
    hass: HomeAssistant, config_entry: MockConfigEntry, remote_dir: Path
) -> None:
    # A file in the way of the folder makes `rclone mkdir` fail.
    remote_dir.parent.mkdir(parents=True, exist_ok=True)
    remote_dir.write_text("in the way")
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_retry_when_binary_unavailable(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.rclone_backup.async_get_rclone_binary",
        side_effect=RcloneBinaryError("offline"),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_newer_token_on_disk_is_kept(
    hass: HomeAssistant, config_entry: MockConfigEntry, config_dir: Path
) -> None:
    # As if Home Assistant stopped after rclone refreshed the token but
    # before the new one was read back.
    stored = f"[local]\ntype = local\ntoken = {OLD_TOKEN}\n"
    on_disk = f"[local]\ntype = local\ntoken = {NEW_TOKEN}\n"
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_RCLONE_CONFIG: stored}
    )
    copy = config_copy(config_dir, config_entry)
    copy.parent.mkdir(parents=True)
    copy.write_text(on_disk)

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.data[CONF_RCLONE_CONFIG] == on_disk
    assert copy.read_text() == on_disk

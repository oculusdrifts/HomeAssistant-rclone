"""Tests for setting up and removing config entries."""

import os
from pathlib import Path
import time
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rclone_backup.binary import RcloneBinaryError
from custom_components.rclone_backup.const import (
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    DOMAIN,
)

from .conftest import LOCAL_CONFIG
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
    # It was the last location, so rclone's own files go too.
    assert not (config_dir / ".cache" / DOMAIN).exists()


async def test_remove_one_of_two(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    config_dir: Path,
    tmp_path: Path,
) -> None:
    other = MockConfigEntry(
        domain=DOMAIN, data={**setup_entry.data, CONF_PATH: str(tmp_path / "b")}
    )
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_remove(setup_entry.entry_id)
    await hass.async_block_till_done()

    assert not config_copy(config_dir, setup_entry).exists()
    assert config_copy(config_dir, other).exists()


async def test_stale_flow_configs_removed(
    hass: HomeAssistant, config_entry: MockConfigEntry, config_dir: Path
) -> None:
    directory = config_dir / ".cache" / DOMAIN / "config"
    directory.mkdir(parents=True)
    stale, current = directory / "flow-a.conf", directory / "flow-b.conf"
    stale.write_text(LEFTOVER)
    current.write_text(LEFTOVER)
    two_hours_ago = time.time() - 7200
    os.utime(stale, (two_hours_ago, two_hours_ago))
    config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert not stale.exists()
    # Possibly a check that's running now.
    assert current.exists()


LEFTOVER = "[x]\ntype = local\n"


async def test_refreshed_config_is_stored(
    hass: HomeAssistant, setup_entry: MockConfigEntry, config_dir: Path
) -> None:
    updated = setup_entry.data[CONF_RCLONE_CONFIG] + "nounc = true\n"
    config_copy(config_dir, setup_entry).write_text(updated)

    await setup_entry.runtime_data.list_files()

    assert setup_entry.data[CONF_RCLONE_CONFIG] == updated


async def test_unloaded_location_stores_nothing(
    hass: HomeAssistant, setup_entry: MockConfigEntry, config_dir: Path
) -> None:
    # A transfer still running on the wrapper from before an unload.
    rclone = setup_entry.runtime_data
    stored = setup_entry.data[CONF_RCLONE_CONFIG]
    assert await hass.config_entries.async_unload(setup_entry.entry_id)

    config_copy(config_dir, setup_entry).write_text(stored + "nounc = true\n")
    await rclone.list_files()

    assert setup_entry.data[CONF_RCLONE_CONFIG] == stored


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
        side_effect=RcloneBinaryError("offline", permanent=False),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason == "rclone isn't available: offline"


async def test_error_when_no_rclone_for_this_machine(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.rclone_backup.async_get_rclone_binary",
        side_effect=RcloneBinaryError("No rclone download for the mips architecture"),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    # Retrying won't help, so it isn't retried.
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert "mips" in config_entry.reason
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"setup_failed_{config_entry.entry_id}"
    )
    assert issue is not None

    # Removing the location removes its issue.
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue.issue_id) is None


async def test_error_when_backend_unknown(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        data={**config_entry.data, CONF_RCLONE_CONFIG: "[local]\ntype = nope\n"},
    )

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert "Reconfigure" in config_entry.reason
    issue_id = f"setup_failed_{config_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "nope" in issue.translation_placeholders["error"]

    # Fixed: the issue goes once the location starts.
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_RCLONE_CONFIG: LOCAL_CONFIG}
    )
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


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

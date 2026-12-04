"""Tests for the config flow."""

from pathlib import Path
from typing import Any

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rclone_backup.const import (
    CONF_EXTRA_FLAGS,
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    CONF_STALL_TIMEOUT,
    DOMAIN,
    SECTION_ADVANCED,
)

from .conftest import LOCAL_CONFIG


def form(config: str, remote: str, path: str, rclone_path: str = "") -> dict[str, Any]:
    return {
        CONF_RCLONE_CONFIG: config,
        CONF_REMOTE: remote,
        CONF_PATH: path,
        SECTION_ADVANCED: {CONF_RCLONE_PATH: rclone_path},
    }


async def submit(hass: HomeAssistant, user_input: dict[str, Any]) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def test_create_entry(
    hass: HomeAssistant, rclone_binary: str, remote_dir: Path, config_dir: Path
) -> None:
    result = await submit(hass, form(LOCAL_CONFIG, "", f"{remote_dir}/", rclone_binary))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"local:{remote_dir}"
    assert result["data"] == {
        CONF_RCLONE_CONFIG: LOCAL_CONFIG,
        CONF_REMOTE: "local",
        CONF_PATH: str(remote_dir),
        CONF_RCLONE_PATH: rclone_binary,
    }
    assert remote_dir.is_dir()
    # The temporary config written for the check is cleaned up.
    assert not list((config_dir / ".cache" / DOMAIN / "config").glob("flow-*"))
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("config", "remote", "field", "error"),
    [
        ("type = local\n", "", CONF_RCLONE_CONFIG, "invalid_config"),
        ("# nothing here\n", "", CONF_RCLONE_CONFIG, "no_remotes"),
        (LOCAL_CONFIG + "[other]\ntype = local\n", "", CONF_REMOTE, "remote_required"),
        (LOCAL_CONFIG, "elsewhere", CONF_REMOTE, "remote_not_found"),
    ],
)
async def test_config_errors(
    hass: HomeAssistant,
    rclone_binary: str,
    remote_dir: Path,
    config: str,
    remote: str,
    field: str,
    error: str,
) -> None:
    result = await submit(hass, form(config, remote, str(remote_dir), rclone_binary))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: error}


async def test_pick_one_of_several_remotes(
    hass: HomeAssistant, rclone_binary: str, remote_dir: Path
) -> None:
    config = "[other]\ntype = local\n" + LOCAL_CONFIG
    result = await submit(hass, form(config, "local:", str(remote_dir), rclone_binary))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REMOTE] == "local"


async def test_cannot_connect(hass: HomeAssistant, rclone_binary: str) -> None:
    config = "[bad]\ntype = no-such-backend\n"
    result = await submit(hass, form(config, "", "Backups", rclone_binary))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert "no-such-backend" in result["description_placeholders"]["error"]


async def test_rclone_unavailable(hass: HomeAssistant, tmp_path: Path) -> None:
    missing = str(tmp_path / "missing-rclone")
    result = await submit(hass, form(LOCAL_CONFIG, "", "Backups", missing))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "rclone_unavailable"}


async def test_already_configured(
    hass: HomeAssistant, config_entry: MockConfigEntry, remote_dir: Path
) -> None:
    config_entry.add_to_hass(hass)

    result = await submit(hass, form(LOCAL_CONFIG, "local", str(remote_dir)))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def configure_options(
    hass: HomeAssistant, entry: MockConfigEntry, user_input: dict[str, Any]
) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    return await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )


async def test_options_applied(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    result = await configure_options(
        hass, setup_entry, {CONF_EXTRA_FLAGS: "--bwlimit 50M", CONF_STALL_TIMEOUT: 5}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_entry.options == {
        CONF_EXTRA_FLAGS: "--bwlimit 50M",
        CONF_STALL_TIMEOUT: 5,
    }
    # The entry was reloaded with the new settings.
    rclone = setup_entry.runtime_data
    assert rclone._extra_args == ["--bwlimit=50M"]
    assert rclone._stall_timeout == 300
    await rclone.list_files()


@pytest.mark.parametrize(
    ("flags", "errors", "detail"),
    [
        ("--config /tmp/x", {CONF_EXTRA_FLAGS: "flag_not_allowed"}, "--config"),
        ("--bwlimit", {CONF_EXTRA_FLAGS: "flag_needs_value"}, "--bwlimit"),
        ("--bwlimit fast", {"base": "cannot_connect"}, "bwlimit"),
    ],
)
async def test_options_refused(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    flags: str,
    errors: dict[str, str],
    detail: str,
) -> None:
    result = await configure_options(
        hass, setup_entry, {CONF_EXTRA_FLAGS: flags, CONF_STALL_TIMEOUT: 10}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors
    placeholders = result["description_placeholders"]
    assert detail in placeholders["flag"] + placeholders["error"]
    assert setup_entry.options == {}

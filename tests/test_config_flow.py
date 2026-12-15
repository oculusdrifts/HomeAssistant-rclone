"""Tests for the config flow."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rclone_backup.config_flow import read_location, unchecked_bucket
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

from .conftest import LOCAL_CONFIG, WebDav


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
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "paste"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "paste"
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


@pytest.mark.parametrize(
    ("config", "path", "expected"),
    [
        ("[r2]\ntype = s3\nno_check_bucket = true\n", "ha/Backups", "ha"),
        ("[r2]\ntype = s3\nno_check_bucket = True\n", "/ha/", "ha"),
        ("[r2]\ntype = s3\nno_check_bucket = 1\n", "ha", "ha"),
        ("[r2]\ntype = s3\nno_check_bucket = true\n", "", None),
        ("[r2]\ntype = s3\nno_check_bucket = false\n", "ha/Backups", None),
        ("[r2]\ntype = s3\n", "ha/Backups", None),
        ("[r2]\ntype = local\nno_check_bucket = true\n", "ha/Backups", None),
        ("[other]\ntype = s3\nno_check_bucket = true\n", "ha/Backups", None),
        ("not config", "ha/Backups", None),
    ],
)
def test_unchecked_bucket(config: str, path: str, expected: str | None) -> None:
    assert unchecked_bucket(config, "r2", path) == expected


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
    await finish(hass, result, rclone_binary, remote_dir)


async def finish(
    hass: HomeAssistant, result: dict[str, Any], rclone_binary: str, remote_dir: Path
) -> None:
    """Correct the form and check the flow then adds the location."""
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], form(LOCAL_CONFIG, "", str(remote_dir), rclone_binary)
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_pick_one_of_several_remotes(
    hass: HomeAssistant, rclone_binary: str, remote_dir: Path
) -> None:
    config = "[other]\ntype = local\n" + LOCAL_CONFIG
    result = await submit(hass, form(config, "local:", str(remote_dir), rclone_binary))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REMOTE] == "local"


async def test_cannot_connect(
    hass: HomeAssistant, rclone_binary: str, remote_dir: Path
) -> None:
    config = "[bad]\ntype = no-such-backend\n"
    result = await submit(hass, form(config, "", "Backups", rclone_binary))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert "no-such-backend" in result["description_placeholders"]["error"]
    await finish(hass, result, rclone_binary, remote_dir)


async def test_rclone_unavailable(
    hass: HomeAssistant, tmp_path: Path, rclone_binary: str, remote_dir: Path
) -> None:
    missing = str(tmp_path / "missing-rclone")
    result = await submit(hass, form(LOCAL_CONFIG, "", "Backups", missing))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "rclone_unavailable"}
    await finish(hass, result, rclone_binary, remote_dir)


async def test_rclone_path_left_empty(
    hass: HomeAssistant, rclone_binary: str, remote_dir: Path
) -> None:
    # The downloaded rclone is used, and no path is stored with the entry.
    with (
        patch(
            "custom_components.rclone_backup.config_flow.async_get_rclone_binary",
            return_value=rclone_binary,
        ),
        patch(
            "custom_components.rclone_backup.async_get_rclone_binary",
            return_value=rclone_binary,
        ),
    ):
        result = await submit(hass, form(LOCAL_CONFIG, "", str(remote_dir)))
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_RCLONE_PATH not in result["data"]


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

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_EXTRA_FLAGS: "--bwlimit 1M", CONF_STALL_TIMEOUT: 10}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_entry.options[CONF_EXTRA_FLAGS] == "--bwlimit 1M"


async def test_options_for_entry_not_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    # Checked with a config written just for the check.
    config_entry.add_to_hass(hass)

    result = await configure_options(
        hass, config_entry, {CONF_EXTRA_FLAGS: "--bwlimit fast", CONF_STALL_TIMEOUT: 5}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_EXTRA_FLAGS: "--bwlimit 1M", CONF_STALL_TIMEOUT: 5}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


def dav_entry(webdav: WebDav, rclone_binary: str, password: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="dav:Backups",
        data={
            CONF_RCLONE_CONFIG: webdav.config(password),
            CONF_REMOTE: "dav",
            CONF_PATH: "Backups",
            CONF_RCLONE_PATH: rclone_binary,
        },
    )


async def test_rejected_credentials_start_reauth(
    hass: HomeAssistant, webdav: WebDav, rclone_binary: str
) -> None:
    entry = dav_entry(webdav, rclone_binary, "wrong")
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"
    assert flow["step_id"] == "reauth_confirm"

    # Still the wrong password: the form says why.
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_RCLONE_CONFIG: webdav.config("wrong")}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert "401" in result["description_placeholders"]["error"]

    # A config without the remote is turned down before rclone runs.
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_RCLONE_CONFIG: LOCAL_CONFIG}
    )
    assert result["errors"] == {CONF_REMOTE: "remote_not_found"}

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_RCLONE_CONFIG: webdav.config("right")}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_RCLONE_CONFIG] == webdav.config("right")
    assert entry.state is ConfigEntryState.LOADED
    assert (webdav.root / "Backups").is_dir()


async def test_rejected_s3_key_starts_reauth(
    hass: HomeAssistant, s3_server: tuple[str, Path], rclone_binary: str
) -> None:
    # rclone mkdir only says the folder "is a file" here, whatever the reason.
    endpoint, root = s3_server

    def config(key: str) -> str:
        return (
            f"[s3]\ntype = s3\nprovider = Rclone\nendpoint = {endpoint}\n"
            f"access_key_id = {key}\nsecret_access_key = GOODSECRET\n"
        )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="s3:bucket/Backups",
        data={
            CONF_RCLONE_CONFIG: config("OLDKEY"),
            CONF_REMOTE: "s3",
            CONF_PATH: "bucket/Backups",
            CONF_RCLONE_PATH: rclone_binary,
        },
    )
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "is a file" not in (entry.reason or "")
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_RCLONE_CONFIG: config("GOODKEY")}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert (root / "bucket").is_dir()


async def test_unreachable_remote_retries_without_reauth(
    hass: HomeAssistant, webdav: WebDav, rclone_binary: str
) -> None:
    entry = dav_entry(webdav, rclone_binary, "right")
    entry.add_to_hass(hass)
    entry_data = {**entry.data}
    entry_data[CONF_RCLONE_CONFIG] = entry_data[CONF_RCLONE_CONFIG].replace(
        webdav.url, "http://127.0.0.1:9"
    )
    hass.config_entries.async_update_entry(entry, data=entry_data)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def start_reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, Any]:
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    return result


async def test_reconfigure_folder(
    hass: HomeAssistant, setup_entry: MockConfigEntry, tmp_path: Path
) -> None:
    result = await start_reconfigure(hass, setup_entry)
    new_dir = tmp_path / "elsewhere"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        form("", "", str(new_dir), setup_entry.data[CONF_RCLONE_PATH]),
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    # The stored config was kept, since none was pasted.
    assert setup_entry.data[CONF_RCLONE_CONFIG] == LOCAL_CONFIG
    assert setup_entry.data[CONF_PATH] == str(new_dir)
    assert setup_entry.title == f"local:{new_dir}"
    assert new_dir.is_dir()
    assert setup_entry.state is ConfigEntryState.LOADED


async def test_reconfigure_errors(
    hass: HomeAssistant, setup_entry: MockConfigEntry, tmp_path: Path
) -> None:
    other = MockConfigEntry(
        domain=DOMAIN,
        data={**setup_entry.data, CONF_PATH: str(tmp_path / "taken")},
    )
    other.add_to_hass(hass)
    binary = setup_entry.data[CONF_RCLONE_PATH]
    result = await start_reconfigure(hass, setup_entry)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], form("", "", str(tmp_path / "taken"), binary)
    )
    assert result["errors"] == {"base": "already_configured"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], form("", "nowhere", str(tmp_path / "x"), binary)
    )
    assert result["errors"] == {CONF_REMOTE: "remote_not_found"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        form("[bad]\ntype = no-such-backend\n", "", str(tmp_path / "x"), binary),
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert "no-such-backend" in result["description_placeholders"]["error"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], form("", "", str(tmp_path / "x"), binary)
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert setup_entry.data[CONF_RCLONE_CONFIG] == LOCAL_CONFIG


async def test_options_checked_through_the_loaded_entry(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    # A loaded location checks the flags with its own config file, so a token
    # rclone refreshes meanwhile is kept with the entry.
    with patch(
        "custom_components.rclone_backup.config_flow.async_check_remote",
        side_effect=AssertionError("checked with a temporary config"),
    ):
        result = await configure_options(
            hass, setup_entry, {CONF_EXTRA_FLAGS: "--bwlimit 1M", CONF_STALL_TIMEOUT: 5}
        )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reconfigure_refused_during_transfer(
    hass: HomeAssistant, setup_entry: MockConfigEntry, tmp_path: Path
) -> None:
    setup_entry.runtime_data.active_operations = 1
    result = await start_reconfigure(hass, setup_entry)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        form("", "", str(tmp_path / "x"), setup_entry.data[CONF_RCLONE_PATH]),
    )

    assert result["errors"] == {"base": "transfer_in_progress"}

    setup_entry.runtime_data.active_operations = 0
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        form("", "", str(tmp_path / "x"), setup_entry.data[CONF_RCLONE_PATH]),
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"


async def test_reauth_refused_during_transfer(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    setup_entry.runtime_data.active_operations = 1
    result = await setup_entry.start_reauth_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RCLONE_CONFIG: LOCAL_CONFIG}
    )

    assert result["errors"] == {"base": "transfer_in_progress"}

    setup_entry.runtime_data.active_operations = 0
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RCLONE_CONFIG: LOCAL_CONFIG}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (" Backups/ ", "Backups"),
        ("/srv/backups/", "/srv/backups"),
        ("/", "/"),
        ("", ""),
    ],
)
async def test_read_location_path(path: str, expected: str) -> None:
    _, _, folder, _ = read_location({CONF_PATH: path})
    assert folder == expected


async def test_options_refused_during_transfer(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    # Saving the options reloads the location under the backup.
    setup_entry.runtime_data.active_operations = 1
    result = await configure_options(
        hass, setup_entry, {CONF_EXTRA_FLAGS: "--bwlimit 1M", CONF_STALL_TIMEOUT: 5}
    )

    assert result["errors"] == {"base": "transfer_in_progress"}
    assert setup_entry.options == {}

    setup_entry.runtime_data.active_operations = 0
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_EXTRA_FLAGS: "--bwlimit 1M", CONF_STALL_TIMEOUT: 5}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_backup_started_during_the_check(
    hass: HomeAssistant, setup_entry: MockConfigEntry, tmp_path: Path
) -> None:
    # The remote check takes a while, and a backup can start meanwhile.
    rclone = setup_entry.runtime_data

    async def check_remote(*args: Any) -> str:
        rclone.active_operations = 1
        return LOCAL_CONFIG

    async def check_flags(*args: Any) -> str:
        rclone.active_operations = 1
        return ""

    with patch(
        "custom_components.rclone_backup.config_flow.async_check_remote",
        side_effect=check_remote,
    ):
        result = await setup_entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_RCLONE_CONFIG: LOCAL_CONFIG}
        )
        assert result["errors"] == {"base": "transfer_in_progress"}

        rclone.active_operations = 0
        result = await start_reconfigure(hass, setup_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            form("", "", str(tmp_path / "x"), setup_entry.data[CONF_RCLONE_PATH]),
        )
        assert result["errors"] == {"base": "transfer_in_progress"}

    rclone.active_operations = 0
    with patch(
        "custom_components.rclone_backup.config_flow.RcloneOptionsFlow._async_check_options",
        side_effect=check_flags,
    ):
        result = await configure_options(
            hass, setup_entry, {CONF_EXTRA_FLAGS: "--bwlimit 1M", CONF_STALL_TIMEOUT: 5}
        )
    assert result["errors"] == {"base": "transfer_in_progress"}
    assert setup_entry.options == {}
    assert setup_entry.state is ConfigEntryState.LOADED

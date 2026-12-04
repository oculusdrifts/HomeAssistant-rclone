"""Tests for diagnostics."""

import json
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.rclone_backup.const import (
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    DOMAIN,
)
from custom_components.rclone_backup.diagnostics import (
    async_get_config_entry_diagnostics,
    describe_config,
    redact_urls,
)
from custom_components.rclone_backup.rclone import RcloneError

SECRET = "hunter2-not-for-diagnostics"


async def test_describe_config_hides_values() -> None:
    text = (
        "[box]\ntype = s3\nprovider = Cloudflare\n"
        f"access_key_id = {SECRET}\nsecret_access_key = {SECRET}\n"
        f"[safe]\ntype = crypt\nremote = box:bucket\npassword = {SECRET}\n"
    )

    described = describe_config(text)

    assert described == {
        "box": {
            "type": "s3",
            "provider": "Cloudflare",
            "other_settings": ["access_key_id", "secret_access_key"],
        },
        "safe": {"type": "crypt", "other_settings": ["password", "remote"]},
    }
    assert SECRET not in json.dumps(described)


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    rclone_binary: str,
    remote_dir: Path,
) -> None:
    assert await async_setup_component(hass, "diagnostics", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="local",
        data={
            CONF_RCLONE_CONFIG: f"[local]\ntype = local\nnote = {SECRET}\n",
            CONF_REMOTE: "local",
            CONF_PATH: str(remote_dir),
            CONF_RCLONE_PATH: rclone_binary,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (remote_dir / "a_2026-12-04_05.29_11111111.tar").write_bytes(b"12345")
    # Make rclone fail once, so there's an error to report.
    entry.runtime_data._remote = "missing"
    with pytest.raises(RcloneError):
        await entry.runtime_data.list_files()
    entry.runtime_data._remote = "local"

    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert SECRET not in json.dumps(result)
    assert result["remotes"] == {"local": {"type": "local", "other_settings": ["note"]}}
    assert result["state"] == "loaded"
    assert result["own_rclone_binary"] is True
    assert result["rclone_version"].startswith("rclone v")
    assert result["folder"] == {
        "files": 1,
        "archives": 1,
        "metadata_files": 0,
        "partial_files": 0,
        "total_bytes": 5,
    }
    assert result["last_error"]["command"] == "lsjson"
    assert "missing" in result["last_error"]["message"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            'Propfind "https://cloud.example.com/public.php/webdav/s3cr3tToken/": 401',
            'Propfind "https://cloud.example.com/...": 401',
        ),
        (
            "couldn't connect to sftp://u@host:22/home/u?x=1 refused",
            "couldn't connect to sftp://u@host:22/... refused",
        ),
        ("directory not found", "directory not found"),
    ],
)
async def test_redact_urls(text: str, expected: str) -> None:
    assert redact_urls(text) == expected


async def test_describe_config_unreadable() -> None:
    assert describe_config("not a config") == {"error": "MissingSectionHeaderError"}


async def test_diagnostics_not_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)

    result = await async_get_config_entry_diagnostics(hass, config_entry)

    assert result["state"] == "not_loaded"
    assert "folder" not in result


async def test_diagnostics_when_rclone_fails(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await async_setup_component(hass, "diagnostics", {})

    async def fail(*args: object) -> None:
        raise RcloneError("lsjson", 1, 'Get "https://dav.example.com/s/t0ken/": 500')

    monkeypatch.setattr(setup_entry.runtime_data, "version", fail)
    monkeypatch.setattr(setup_entry.runtime_data, "list_files", fail)

    result = await get_diagnostics_for_config_entry(hass, hass_client, setup_entry)

    expected = {"error": 'Get "https://dav.example.com/...": 500'}
    assert result["rclone_version"] == expected
    assert result["folder"] == expected
    assert "last_error" not in result

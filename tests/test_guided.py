"""Tests for setting up a remote from a form instead of pasted config."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import TextSelectorType
import pytest

from custom_components.rclone_backup.config_flow import GUIDED_SCHEMAS, parse_remotes
from custom_components.rclone_backup.const import (
    CONF_EXTRA_FLAGS,
    CONF_HOST_KEY,
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    CONF_STALL_TIMEOUT,
    DOMAIN,
    SECTION_ADVANCED,
)
from custom_components.rclone_backup.guided import (
    BUILDERS,
    GuidedError,
    read_token,
    remote_name,
    to_config,
)
from custom_components.rclone_backup.rclone import Rclone, RcloneError

from .conftest import WebDav, other_host_key, server_host_key

TOKEN = '{"access_token":"a","token_type":"Bearer","refresh_token":"r","expiry":"2026-12-04T12:00:00Z"}'
AUTHORIZE_OUTPUT = f"""Paste the following into your remote machine --->
{TOKEN}
<---End paste
"""


async def run_step(
    hass: HomeAssistant, step: str, user_input: dict[str, Any], rclone_binary: str
) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    return await again(hass, result, user_input, rclone_binary)


async def again(
    hass: HomeAssistant,
    result: dict[str, Any],
    user_input: dict[str, Any],
    rclone_binary: str,
) -> dict[str, Any]:
    """Submit the same form again, with new values."""
    return await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {**user_input, SECTION_ADVANCED: {CONF_RCLONE_PATH: rclone_binary}},
    )


async def test_remote_name() -> None:
    assert remote_name("sftp", "nas.local") == "sftp-nas.local"
    assert remote_name("webdav", "my host:8080/x") == "webdav-my-host-8080-x"
    assert remote_name("") == "remote"


async def test_to_config() -> None:
    assert to_config("r", {"type": "sftp", "host": "h", "pass": ""}) == (
        "[r]\ntype = sftp\nhost = h\n"
    )
    with pytest.raises(GuidedError):
        to_config("r", {"type": "sftp", "host": "h\n[evil]"})


# The last one is the whole output pasted into a password field, which
# drops the line breaks.
@pytest.mark.parametrize(
    "text", [TOKEN, AUTHORIZE_OUTPUT, AUTHORIZE_OUTPUT.replace("\n", "")]
)
async def test_read_token(text: str) -> None:
    assert read_token(text) == TOKEN


async def test_secrets_are_masked() -> None:
    secrets = {"password", "api_key", "secret_access_key", "key_passphrase", "token"}
    seen = set()
    for schema in GUIDED_SCHEMAS.values():
        for key, value in schema.schema.items():
            if key.schema in secrets:
                assert value.config["type"] == TextSelectorType.PASSWORD, key.schema
                seen.add(key.schema)
    assert seen == secrets


@pytest.mark.parametrize(
    ("step", "secrets", "others"),
    [
        (
            "sftp",
            ["password", "private_key", "key_passphrase"],
            {"host": "h", "username": "u"},
        ),
        ("webdav", ["password"], {"url": "https://h", "username": "u"}),
        ("s3", ["secret_access_key"], {"access_key_id": "id"}),
        ("filen", ["password", "api_key"], {"email": "u"}),
        ("token", ["token"], {"provider": "box"}),
        ("paste", [CONF_RCLONE_CONFIG], {CONF_REMOTE: "r"}),
    ],
)
async def test_secrets_not_sent_back(
    hass: HomeAssistant,
    tmp_path: Path,
    step: str,
    secrets: list[str],
    others: dict[str, str],
) -> None:
    others = {**others, CONF_PATH: "Backups"}
    form = {**others, **dict.fromkeys(secrets, "[r]\ntype = local\n")}

    result = await run_step(hass, step, form, str(tmp_path / "missing"))

    assert result["errors"] == {"base": "rclone_unavailable"}
    suggested = {
        key.schema: key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description
    }
    assert suggested.items() >= others.items()
    assert not suggested.keys() & set(secrets)


@pytest.mark.parametrize("text", ["", "not json", "{broken", '{"no_access": 1}', "[1]"])
async def test_read_token_refused(text: str) -> None:
    with pytest.raises(GuidedError):
        read_token(text)


async def test_webdav(hass: HomeAssistant, webdav: WebDav, rclone_binary: str) -> None:
    form = {
        "url": webdav.url,
        "vendor": "other",
        "username": "u",
        "password": "wrong",
        CONF_PATH: "Backups",
    }
    result = await run_step(hass, "webdav", form, rclone_binary)
    assert result["errors"] == {"base": "cannot_connect"}
    assert "401" in result["description_placeholders"]["error"]

    result = await again(hass, result, {**form, "password": "right"}, rclone_binary)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REMOTE] == "webdav-127.0.0.1"
    config = result["data"][CONF_RCLONE_CONFIG]
    assert "right" not in config
    assert (webdav.root / "Backups").is_dir()
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert entry.state is ConfigEntryState.LOADED


async def test_sftp(
    hass: HomeAssistant, sftp_server: tuple[str, Path], rclone_binary: str
) -> None:
    address, root = sftp_server
    host, port = address.split(":")
    form = {
        "host": host,
        "port": int(port),
        "username": "u",
        "password": "right",
        CONF_PATH: "Backups",
    }

    result = await run_step(hass, "sftp", form, rclone_binary)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert parse_remotes(result["data"][CONF_RCLONE_CONFIG]) == ["sftp-127.0.0.1"]
    assert (root / "Backups").is_dir()


async def test_sftp_form_errors(
    hass: HomeAssistant,
    sftp_server: tuple[str, Path],
    rclone_binary: str,
    tmp_path: Path,
) -> None:
    address, _ = sftp_server
    host, port = address.split(":")
    form = {"host": host, "port": int(port), "username": "u", CONF_PATH: "Backups"}

    result = await run_step(hass, "sftp", form, str(tmp_path / "missing"))
    assert result["errors"] == {"base": "rclone_unavailable"}

    result = await again(hass, result, form, rclone_binary)
    assert result["errors"] == {"base": "credentials_required"}

    def obscure_fails(*args: Any) -> None:
        raise RcloneError("obscure", 1, "ERROR : obscure failed")

    with patch.dict(BUILDERS, {"sftp": obscure_fails}):
        result = await again(hass, result, {**form, "password": "x"}, rclone_binary)
    assert result["errors"] == {"base": "cannot_connect"}

    result = await again(hass, result, {**form, "password": "right"}, rclone_binary)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_sftp_key_is_one_line(hass: HomeAssistant, rclone_binary: str) -> None:
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\ndef\n-----END OPENSSH PRIVATE KEY-----"
    form = {
        "host": "nas",
        "port": 2222,
        "username": "u",
        "private_key": key,
        "key_passphrase": "phrase",
        CONF_PATH: "Backups",
    }
    with patch(
        "custom_components.rclone_backup.config_flow.async_check_remote",
        side_effect=lambda hass, text, *args, **kwargs: text,
    ):
        result = await run_step(hass, "sftp", form, rclone_binary)

    config = result["data"][CONF_RCLONE_CONFIG]
    assert "key_pem = -----BEGIN OPENSSH PRIVATE KEY-----\\nabc\\ndef\\n" in config
    assert "port = 2222" in config
    assert "phrase" not in config
    assert "key_file_pass = " in config


async def test_s3(
    hass: HomeAssistant, s3_server: tuple[str, Path], rclone_binary: str
) -> None:
    endpoint, root = s3_server
    form = {
        "provider": "Rclone",
        "access_key_id": "GOODKEY",
        "secret_access_key": "GOODSECRET",
        "endpoint": endpoint,
        CONF_PATH: "bucket/Backups",
    }

    result = await run_step(hass, "s3", form, rclone_binary)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REMOTE] == "s3-rclone"
    assert result["data"][CONF_PATH] == "bucket/Backups"
    assert (root / "bucket").is_dir()


async def test_s3_cloudflare(
    hass: HomeAssistant,
    s3_server: tuple[str, Path],
    rclone_binary: str,
    tmp_path: Path,
) -> None:
    endpoint, root = s3_server
    form = {
        "provider": "Cloudflare",
        "access_key_id": "GOODKEY",
        "secret_access_key": "GOODSECRET",
        "endpoint": endpoint,
        CONF_PATH: "bucket/Backups",
    }

    # R2 tokens often can't create buckets, so setup doesn't try, and a
    # missing bucket is reported rather than looking like an empty folder.
    result = await run_step(hass, "s3", form, rclone_binary)
    assert result["errors"] == {"base": "bucket_not_found"}
    assert result["description_placeholders"]["error"] == "bucket"
    assert not (root / "bucket").exists()

    # Made through the server, which doesn't see folders added behind it.
    maker = Rclone(rclone_binary, tmp_path / "maker.conf", "maker", "bucket")
    maker.write_config(
        f"[maker]\ntype = s3\nprovider = Rclone\nendpoint = {endpoint}\n"
        "access_key_id = GOODKEY\nsecret_access_key = GOODSECRET\n"
    )
    await maker.mkdir()
    result = await again(hass, result, form, rclone_binary)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    config = result["data"][CONF_RCLONE_CONFIG]
    assert "no_check_bucket = true" in config
    assert "region = auto" in config


async def test_webdav_url_checked(
    hass: HomeAssistant, webdav: WebDav, rclone_binary: str
) -> None:
    form = {
        "url": "nas.local/dav",
        "vendor": "other",
        "username": "u",
        "password": "right",
        CONF_PATH: "Backups",
    }

    result = await run_step(hass, "webdav", form, rclone_binary)
    assert result["errors"] == {"url": "invalid_url"}

    result = await again(hass, result, {**form, "url": webdav.url}, rclone_binary)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("dropbox", "[dropbox]\ntype = dropbox\ntoken = "),
        ("pcloud_eu", "[pcloud_eu]\ntype = pcloud\nhostname = eapi.pcloud.com\n"),
    ],
)
async def test_token(
    hass: HomeAssistant, rclone_binary: str, provider: str, expected: str
) -> None:
    form = {"provider": provider, "token": AUTHORIZE_OUTPUT, CONF_PATH: "Backups"}
    with patch(
        "custom_components.rclone_backup.config_flow.async_check_remote",
        side_effect=lambda hass, text, *args, **kwargs: text,
    ):
        result = await run_step(hass, "token", form, rclone_binary)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    config = result["data"][CONF_RCLONE_CONFIG]
    assert config.startswith(expected)
    assert f"token = {TOKEN}" in config


async def test_token_refused(hass: HomeAssistant, rclone_binary: str) -> None:
    form = {"provider": "box", "token": "nope", CONF_PATH: "Backups"}

    result = await run_step(hass, "token", form, rclone_binary)
    assert result["errors"] == {"token": "invalid_token"}

    with patch(
        "custom_components.rclone_backup.config_flow.async_check_remote",
        side_effect=lambda hass, text, *args, **kwargs: text,
    ):
        result = await again(
            hass, result, {**form, "token": AUTHORIZE_OUTPUT}, rclone_binary
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_filen(hass: HomeAssistant, rclone_binary: str) -> None:
    form = {
        "email": "me@example.com",
        "password": "pw-secret",
        "api_key": "key-secret",
        CONF_PATH: "Backups",
    }
    with patch(
        "custom_components.rclone_backup.config_flow.async_check_remote",
        side_effect=lambda hass, text, *args, **kwargs: text,
    ):
        result = await run_step(hass, "filen", form, rclone_binary)

    config = result["data"][CONF_RCLONE_CONFIG]
    assert config.startswith("[filen]\ntype = filen\nemail = me@example.com\n")
    assert "secret" not in config


def sftp_form(address: str) -> dict[str, Any]:
    host, port = address.split(":")
    return {
        "host": host,
        "port": int(port),
        "username": "u",
        "password": "right",
        CONF_PATH: "Backups",
    }


async def test_sftp_host_key(
    hass: HomeAssistant, sftp_server: tuple[str, Path], rclone_binary: str
) -> None:
    address, root = sftp_server
    form = sftp_form(address)

    result = await run_step(
        hass, "sftp", {**form, CONF_HOST_KEY: "not a key"}, rclone_binary
    )
    assert result["errors"] == {CONF_HOST_KEY: "invalid_host_key"}

    result = await again(
        hass, result, {**form, CONF_HOST_KEY: other_host_key()}, rclone_binary
    )
    assert result["errors"] == {"base": "host_key_rejected"}
    assert "key mismatch" in result["description_placeholders"]["error"]

    # As ssh-keyscan prints it.
    key = server_host_key(root)
    port = address.split(":")[1]
    keyscan = f"# {address} SSH-2.0-rclone\n[127.0.0.1]:{port} {key}\n"
    result = await again(hass, result, {**form, CONF_HOST_KEY: keyscan}, rclone_binary)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.options == {CONF_HOST_KEY: key}
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data._host_keys == [key]


async def test_sftp_host_key_in_options(
    hass: HomeAssistant, sftp_server: tuple[str, Path], rclone_binary: str
) -> None:
    address, root = sftp_server
    result = await run_step(hass, "sftp", sftp_form(address), rclone_binary)
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.options == {}
    options = {CONF_EXTRA_FLAGS: "", CONF_STALL_TIMEOUT: 10}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_HOST_KEY in [str(key) for key in result["data_schema"].schema]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**options, CONF_HOST_KEY: "nope"}
    )
    assert result["errors"] == {CONF_HOST_KEY: "invalid_host_key"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**options, CONF_HOST_KEY: other_host_key()}
    )
    assert result["errors"] == {"base": "host_key_rejected"}

    key = server_host_key(root)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**options, CONF_HOST_KEY: key}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_HOST_KEY] == key
    assert entry.runtime_data._host_keys == [key]
    await entry.runtime_data.list_files()

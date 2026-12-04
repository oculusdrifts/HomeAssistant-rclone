"""Diagnostics for the rclone Backup integration."""

import configparser
from datetime import UTC, datetime
import re
from typing import Any

from homeassistant.core import HomeAssistant

from . import RcloneConfigEntry
from .binary import RCLONE_VERSION
from .const import CONF_PATH, CONF_RCLONE_CONFIG, CONF_RCLONE_PATH, CONF_REMOTE
from .rclone import Rclone, RcloneError

# Values shown as they are. Every other setting in the rclone config is
# listed by name only: any backend can hold a secret under any key.
SHOWN_KEYS = frozenset({"type", "provider", "vendor"})


def describe_config(text: str) -> dict[str, Any]:
    """Return each remote's type and the names of its other settings."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error as err:
        return {"error": type(err).__name__}
    remotes: dict[str, Any] = {}
    for name in parser.sections():
        section = parser[name]
        remotes[name] = {
            **{key: section[key] for key in SHOWN_KEYS if key in section},
            "other_settings": sorted(key for key in section if key not in SHOWN_KEYS),
        }
    return remotes


# rclone's errors quote URLs, and some carry a credential in the path (a
# Nextcloud public share's token, for one). Only the host is kept.
_URL = re.compile(r"\b([a-z][a-z0-9+.-]*://[^/\s\"']+)[^\s\"']*", re.IGNORECASE)


def redact_urls(text: str) -> str:
    """Replace everything after the host in each URL in text."""
    return _URL.sub(r"\1/...", text)


async def describe_folder(rclone: Rclone) -> dict[str, Any]:
    """Count what's in the backup folder."""
    try:
        files = await rclone.list_files()
    except RcloneError as err:
        return {"error": redact_urls(err.reason)}
    names = [file["Name"] for file in files]
    return {
        "files": len(files),
        "archives": sum(name.endswith(".tar") for name in names),
        "metadata_files": sum(name.endswith(".metadata.json") for name in names),
        "partial_files": sum(name.endswith(".partial") for name in names),
        "total_bytes": sum(file.get("Size", 0) for file in files),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: RcloneConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry, without credentials."""
    data: dict[str, Any] = {
        "remote": entry.data[CONF_REMOTE],
        "path": entry.data[CONF_PATH],
        "remotes": describe_config(entry.data[CONF_RCLONE_CONFIG]),
        "options": dict(entry.options),
        "state": entry.state.value,
        "pinned_rclone_version": RCLONE_VERSION,
        "own_rclone_binary": CONF_RCLONE_PATH in entry.data,
    }

    rclone: Rclone | None = getattr(entry, "runtime_data", None)
    if rclone is None:
        return data

    try:
        data["rclone_version"] = await rclone.version()
    except RcloneError as err:
        data["rclone_version"] = {"error": redact_urls(err.reason)}
    data["folder"] = await describe_folder(rclone)
    if rclone.last_error is not None:
        when, last = rclone.last_error
        data["last_error"] = {
            "time": datetime.fromtimestamp(when, UTC).isoformat(),
            "command": last.command,
            "exit_code": last.returncode,
            "message": redact_urls(last.reason),
        }
    return data

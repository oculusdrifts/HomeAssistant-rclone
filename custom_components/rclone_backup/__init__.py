"""Store Home Assistant backups on any remote rclone supports."""

from collections.abc import Callable, Mapping, Sequence
import contextlib
import functools
import logging
from pathlib import Path
import shutil
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import issue_registry as ir

from .binary import RcloneBinaryError, async_get_rclone_binary
from .const import (
    CONF_EXTRA_FLAGS,
    CONF_HOST_KEY,
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    CONF_STALL_TIMEOUT,
    DATA_BACKUP_AGENT_LISTENERS,
    DEFAULT_STALL_MINUTES,
    DOMAIN,
    working_dir,
)
from .flags import FlagError, parse_flags
from .hostkeys import HostKeyError, parse_host_keys
from .rclone import Rclone, RcloneError

_LOGGER = logging.getLogger(__name__)

# A config written for a check in a config flow is removed when the check
# ends. One older than this was left by a crash, and holds credentials.
STALE_FLOW_CONFIG_AGE = 3600

type RcloneConfigEntry = ConfigEntry[Rclone]


def create_rclone(
    hass: HomeAssistant,
    binary: str,
    name: str,
    remote: str,
    path: str,
    on_config_change: Callable[[str], None] | None = None,
    *,
    stall_minutes: float = DEFAULT_STALL_MINUTES,
    extra_args: Sequence[str] = (),
    host_keys: Sequence[str] = (),
) -> Rclone:
    """Return an Rclone wrapper using a config file named after `name`."""
    base = working_dir(hass)
    return Rclone(
        binary,
        base / "config" / f"{name}.conf",
        remote,
        path,
        cache_dir=base / "cache",
        on_config_change=on_config_change,
        stall_timeout=stall_minutes * 60,
        extra_args=extra_args,
        host_keys=host_keys,
    )


def entry_host_keys(options: Mapping[str, Any]) -> list[str]:
    """Return the SFTP host keys pinned in an entry's options."""
    try:
        return parse_host_keys(options.get(CONF_HOST_KEY, ""))
    except HostKeyError as err:
        # Stored after the same check, so only a hand-edited entry gets here.
        _LOGGER.warning("Ignoring the stored SFTP host key: %s", err)
        return []


def entry_flags(options: Mapping[str, Any]) -> list[str]:
    """Return the extra rclone flags from an entry's options."""
    try:
        return parse_flags(options.get(CONF_EXTRA_FLAGS, ""))
    except FlagError as err:
        # Only possible if the allowed flags change between versions.
        _LOGGER.warning("Ignoring extra rclone flags: %s", err)
        return []


async def async_setup_entry(hass: HomeAssistant, entry: RcloneConfigEntry) -> bool:
    """Set up an rclone remote as a backup location."""
    await hass.async_add_executor_job(
        remove_stale_flow_configs, working_dir(hass) / "config"
    )
    try:
        binary = await async_get_rclone_binary(hass, entry.data.get(CONF_RCLONE_PATH))
    except RcloneBinaryError as err:
        # A failed download is retried. No download for this machine, or
        # a configured binary that isn't there, needs the user.
        if err.permanent:
            raise setup_failed(hass, entry, "rclone_unavailable", str(err)) from err
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="rclone_unavailable",
            translation_placeholders={"error": str(err)},
        ) from err

    @callback
    def store_config(text: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_RCLONE_CONFIG: text}
        )

    rclone = create_rclone(
        hass,
        binary,
        entry.entry_id,
        entry.data[CONF_REMOTE],
        entry.data[CONF_PATH],
        on_config_change=store_config,
        stall_minutes=entry.options.get(CONF_STALL_TIMEOUT, DEFAULT_STALL_MINUTES),
        extra_args=entry_flags(entry.options),
        host_keys=entry_host_keys(entry.options),
    )
    stored = entry.data[CONF_RCLONE_CONFIG]
    text = await hass.async_add_executor_job(rclone.restore_config, stored)
    if text != stored:
        _LOGGER.debug("Keeping the newer token rclone saved before the restart")
        store_config(text)
    try:
        await rclone.mkdir()
    except RcloneError as err:
        placeholders = {"error": err.reason}
        if err.auth_failed:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders=placeholders,
            ) from err
        if err.config_invalid:
            raise setup_failed(hass, entry, "invalid_config", err.reason) from err
        if err.host_key_rejected:
            raise setup_failed(hass, entry, "host_key_rejected", err.reason) from err
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders=placeholders,
        ) from err

    ir.async_delete_issue(hass, DOMAIN, setup_issue_id(entry))
    entry.runtime_data = rclone

    def notify_backup_listeners() -> None:
        for listener in hass.data.get(DATA_BACKUP_AGENT_LISTENERS, []):
            listener()

    entry.async_on_unload(entry.async_on_state_change(notify_backup_listeners))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RcloneConfigEntry) -> bool:
    """Unload a config entry."""
    entry.runtime_data.retire()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: RcloneConfigEntry) -> None:
    """Delete the config file copy, which holds the remote's credentials."""
    ir.async_delete_issue(hass, DOMAIN, setup_issue_id(entry))
    path = working_dir(hass) / "config" / f"{entry.entry_id}.conf"
    await hass.async_add_executor_job(functools.partial(path.unlink, missing_ok=True))
    others = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    if not others and not hass.config_entries.flow.async_progress_by_handler(DOMAIN):
        # The last location is gone, so the downloaded rclone and its cache
        # are no longer needed.
        await hass.async_add_executor_job(
            functools.partial(shutil.rmtree, working_dir(hass), ignore_errors=True)
        )


def setup_issue_id(entry: RcloneConfigEntry) -> str:
    """Return the ID of the repair issue for a location that can't start."""
    return f"setup_failed_{entry.entry_id}"


def setup_failed(
    hass: HomeAssistant, entry: RcloneConfigEntry, key: str, error: str
) -> ConfigEntryError:
    """Open a repair issue for a failure only the user can fix, and return the error."""
    # Not retried, so without the issue nothing would point the user at it.
    create_setup_issue(hass, entry, key, error)
    return ConfigEntryError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"error": error},
    )


def create_setup_issue(
    hass: HomeAssistant, entry: RcloneConfigEntry, key: str, error: str
) -> None:
    """Open the repair issue for a location that can't work until the user acts."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        setup_issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=(
            "host_key_rejected" if key == "host_key_rejected" else "setup_failed"
        ),
        translation_placeholders={"title": entry.title, "error": error},
    )


def remove_stale_flow_configs(directory: Path) -> None:
    """Delete config and known_hosts files left behind by config flow checks."""
    cutoff = time.time() - STALE_FLOW_CONFIG_AGE
    for path in directory.glob("flow-*"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()

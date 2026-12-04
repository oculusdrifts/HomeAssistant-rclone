"""Store Home Assistant backups on any remote rclone supports."""

from collections.abc import Callable, Mapping, Sequence
import functools
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .binary import RcloneBinaryError, async_get_rclone_binary
from .const import (
    CONF_EXTRA_FLAGS,
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    CONF_STALL_TIMEOUT,
    DATA_BACKUP_AGENT_LISTENERS,
    DEFAULT_STALL_MINUTES,
    working_dir,
)
from .flags import FlagError, parse_flags
from .rclone import Rclone, RcloneError

_LOGGER = logging.getLogger(__name__)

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
    )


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
    try:
        binary = await async_get_rclone_binary(hass, entry.data.get(CONF_RCLONE_PATH))
    except RcloneBinaryError as err:
        raise ConfigEntryNotReady(str(err)) from err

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
    )
    stored = entry.data[CONF_RCLONE_CONFIG]
    text = await hass.async_add_executor_job(rclone.restore_config, stored)
    if text != stored:
        _LOGGER.debug("Keeping the newer token rclone saved before the restart")
        store_config(text)
    try:
        await rclone.mkdir()
    except RcloneError as err:
        if err.auth_failed:
            raise ConfigEntryAuthFailed(err.reason) from err
        raise ConfigEntryNotReady(str(err)) from err

    entry.runtime_data = rclone

    def notify_backup_listeners() -> None:
        for listener in hass.data.get(DATA_BACKUP_AGENT_LISTENERS, []):
            listener()

    entry.async_on_unload(entry.async_on_state_change(notify_backup_listeners))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RcloneConfigEntry) -> bool:
    """Unload a config entry."""
    return True


async def async_remove_entry(hass: HomeAssistant, entry: RcloneConfigEntry) -> None:
    """Delete the config file copy, which holds the remote's credentials."""
    path = working_dir(hass) / "config" / f"{entry.entry_id}.conf"
    await hass.async_add_executor_job(functools.partial(path.unlink, missing_ok=True))

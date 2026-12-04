"""Store Home Assistant backups on any remote rclone supports."""

from collections.abc import Callable
import functools

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from .binary import RcloneBinaryError, async_get_rclone_binary
from .const import (
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    DATA_BACKUP_AGENT_LISTENERS,
    working_dir,
)
from .rclone import Rclone, RcloneError

type RcloneConfigEntry = ConfigEntry[Rclone]


def create_rclone(
    hass: HomeAssistant,
    binary: str,
    name: str,
    remote: str,
    path: str,
    on_config_change: Callable[[str], None] | None = None,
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
    )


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
    )
    await hass.async_add_executor_job(
        rclone.write_config, entry.data[CONF_RCLONE_CONFIG]
    )
    try:
        await rclone.mkdir()
    except RcloneError as err:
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

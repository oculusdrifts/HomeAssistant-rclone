"""Constants for the rclone Backup integration."""

from collections.abc import Callable
from pathlib import Path
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.util.hass_dict import HassKey

DOMAIN: Final = "rclone_backup"

CONF_RCLONE_CONFIG: Final = "rclone_config"
CONF_REMOTE: Final = "remote"
CONF_PATH: Final = "path"
CONF_RCLONE_PATH: Final = "rclone_path"

# Options
CONF_EXTRA_FLAGS: Final = "extra_flags"
CONF_STALL_TIMEOUT: Final = "stall_timeout"
CONF_HOST_KEY: Final = "host_key"

SECTION_ADVANCED: Final = "advanced"

DEFAULT_PATH: Final = "HomeAssistant/Backups"
DEFAULT_STALL_MINUTES: Final = 10

DATA_BACKUP_AGENT_LISTENERS: HassKey[list[Callable[[], None]]] = HassKey(
    f"{DOMAIN}.backup_agent_listeners"
)


def working_dir(hass: HomeAssistant) -> Path:
    """Return the directory for the rclone binary, config copies and cache.

    It lives under .cache, which Home Assistant leaves out of its backups. The
    binary doesn't belong in every backup, and the config files are rebuilt
    from the config entries on startup.
    """
    return Path(hass.config.path(".cache", DOMAIN))

"""Config flow for the rclone Backup integration."""

from collections.abc import Sequence
import configparser
from typing import Any, override
from uuid import uuid4

try:
    import probatio as vol
except ImportError:  # Home Assistant before 2026.9
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from . import create_rclone
from .binary import RCLONE_VERSION, RcloneBinaryError, async_get_rclone_binary
from .const import (
    CONF_EXTRA_FLAGS,
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    CONF_STALL_TIMEOUT,
    DEFAULT_PATH,
    DEFAULT_STALL_MINUTES,
    DOMAIN,
    SECTION_ADVANCED,
)
from .flags import FlagError, parse_flags
from .rclone import RcloneError


def parse_remotes(text: str) -> list[str]:
    """Return the names of the remotes defined in rclone config text."""
    # rclone.conf is INI. Values such as OAuth tokens contain % signs, so
    # interpolation has to be off.
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(text)
    return parser.sections()


async def async_check_remote(
    hass: HomeAssistant,
    text: str,
    remote: str,
    path: str,
    rclone_path: str | None,
    extra_args: Sequence[str] = (),
) -> str | tuple[str, str]:
    """Create the folder on the remote and list it.

    Returns the config text to store, which rclone may have rewritten with
    a refreshed token, or an (error key, detail) pair.
    """
    try:
        binary = await async_get_rclone_binary(hass, rclone_path or None)
    except RcloneBinaryError as err:
        return "rclone_unavailable", str(err)

    rclone = create_rclone(
        hass, binary, f"flow-{uuid4().hex}", remote, path, extra_args=extra_args
    )
    try:
        await hass.async_add_executor_job(rclone.write_config, text)
        await rclone.mkdir()
        await rclone.list_files()
    except RcloneError as err:
        return "cannot_connect", err.reason
    finally:
        await hass.async_add_executor_job(rclone.remove_config)
    return rclone.config_text or text


USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_RCLONE_CONFIG): TextSelector(
            TextSelectorConfig(multiline=True)
        ),
        vol.Optional(CONF_REMOTE, default=""): str,
        vol.Required(CONF_PATH, default=DEFAULT_PATH): str,
        vol.Required(SECTION_ADVANCED): section(
            vol.Schema({vol.Optional(CONF_RCLONE_PATH, default=""): str}),
            {"collapsed": True},
        ),
    }
)


class RcloneConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add an rclone remote as a backup location."""

    VERSION = 1

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the remote's config and the folder to use."""
        errors: dict[str, str] = {}
        placeholders = {"version": RCLONE_VERSION, "error": ""}

        if user_input is not None:
            text = user_input[CONF_RCLONE_CONFIG].strip() + "\n"
            remote = user_input.get(CONF_REMOTE, "").strip().removesuffix(":")
            path = user_input[CONF_PATH].strip().rstrip("/")
            advanced = user_input.get(SECTION_ADVANCED, {})
            rclone_path = advanced.get(CONF_RCLONE_PATH, "").strip()

            try:
                remotes = parse_remotes(text)
            except configparser.Error:
                errors[CONF_RCLONE_CONFIG] = "invalid_config"
            else:
                if not remotes:
                    errors[CONF_RCLONE_CONFIG] = "no_remotes"
                elif not remote and len(remotes) > 1:
                    errors[CONF_REMOTE] = "remote_required"
                elif not remote:
                    remote = remotes[0]
                elif remote not in remotes:
                    errors[CONF_REMOTE] = "remote_not_found"

            if not errors:
                self._async_abort_entries_match({CONF_REMOTE: remote, CONF_PATH: path})
                result = await async_check_remote(
                    self.hass, text, remote, path, rclone_path
                )
                if isinstance(result, tuple):
                    errors["base"], placeholders["error"] = result
                else:
                    data = {
                        CONF_RCLONE_CONFIG: result,
                        CONF_REMOTE: remote,
                        CONF_PATH: path,
                    }
                    if rclone_path:
                        data[CONF_RCLONE_PATH] = rclone_path
                    return self.async_create_entry(title=f"{remote}:{path}", data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RcloneOptionsFlow:
        """Return the options flow."""
        return RcloneOptionsFlow()


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_EXTRA_FLAGS, default=""): str,
        vol.Required(CONF_STALL_TIMEOUT, default=DEFAULT_STALL_MINUTES): NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=1440,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="min",
            )
        ),
    }
)


class RcloneOptionsFlow(OptionsFlowWithReload):
    """Tune how rclone talks to the remote."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for extra flags and the stall timeout."""
        errors: dict[str, str] = {}
        placeholders = {"flag": "", "error": ""}

        if user_input is not None:
            text = user_input.get(CONF_EXTRA_FLAGS, "").strip()
            try:
                flags = parse_flags(text)
            except FlagError as err:
                errors[CONF_EXTRA_FLAGS] = err.key
                placeholders["flag"] = err.flag
            else:
                # rclone checks the values, such as a --bwlimit it can't parse.
                data = self.config_entry.data
                result = await async_check_remote(
                    self.hass,
                    data[CONF_RCLONE_CONFIG],
                    data[CONF_REMOTE],
                    data[CONF_PATH],
                    data.get(CONF_RCLONE_PATH),
                    flags,
                )
                if isinstance(result, tuple):
                    errors["base"], placeholders["error"] = result
                else:
                    return self.async_create_entry(
                        data={
                            CONF_EXTRA_FLAGS: text,
                            CONF_STALL_TIMEOUT: int(user_input[CONF_STALL_TIMEOUT]),
                        }
                    )

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, user_input or self.config_entry.options
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

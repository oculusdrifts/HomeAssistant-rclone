"""Config flow for the rclone Backup integration."""

from collections.abc import Mapping, Sequence
import configparser
from typing import Any, override
from uuid import uuid4

try:
    import probatio as vol
except ImportError:  # pragma: no cover - Home Assistant before 2026.9
    import voluptuous as vol  # type: ignore[no-redef]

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
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import RcloneConfigEntry, create_rclone, entry_flags, entry_host_keys
from .binary import RCLONE_VERSION, RcloneBinaryError, async_get_rclone_binary
from .const import (
    CONF_EXTRA_FLAGS,
    CONF_HOST_KEY,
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
from .guided import (
    BUILDERS,
    FILEN,
    S3,
    S3_PROVIDERS,
    SFTP,
    TOKEN,
    TOKEN_BACKENDS,
    WEBDAV,
    WEBDAV_VENDORS,
    GuidedError,
)
from .hostkeys import HostKeyError, has_sftp, parse_host_keys
from .rclone import Rclone, RcloneError


def parse_remotes(text: str) -> list[str]:
    """Return the names of the remotes defined in rclone config text."""
    # rclone.conf is INI. Values such as OAuth tokens contain % signs, so
    # interpolation has to be off.
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(text)
    return parser.sections()


def unchecked_bucket(text: str, remote: str, path: str) -> str | None:
    """Return the bucket in path if rclone is told not to check that it exists.

    That's an S3 remote with no_check_bucket set. Creating the folder does
    nothing there, and listing a missing bucket looks like an empty folder.
    """
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    if not parser.has_section(remote):
        return None
    section = parser[remote]
    if section.get("type") != "s3":
        return None
    if section.get("no_check_bucket", "").strip().lower() not in ("1", "t", "true"):
        return None
    return path.strip("/").split("/", 1)[0] or None


async def async_check_remote(
    hass: HomeAssistant,
    text: str,
    remote: str,
    path: str,
    rclone_path: str | None,
    extra_args: Sequence[str] = (),
    host_keys: Sequence[str] = (),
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
        hass,
        binary,
        f"flow-{uuid4().hex}",
        remote,
        path,
        extra_args=extra_args,
        host_keys=host_keys,
    )
    try:
        await hass.async_add_executor_job(rclone.write_config, text)
        await rclone.mkdir()
        await rclone.list_files()
        bucket = unchecked_bucket(text, remote, path)
        if bucket and not await rclone.bucket_exists(bucket):
            return "bucket_not_found", bucket
    except RcloneError as err:
        return connect_error(err)
    finally:
        await hass.async_add_executor_job(rclone.remove_config)
    return rclone.config_text or text


def connect_error(err: RcloneError) -> tuple[str, str]:
    """Return the form error for a remote that failed its check."""
    if err.host_key_rejected:
        return "host_key_rejected", err.reason
    return "cannot_connect", err.reason


def choose_remote(text: str, remote: str) -> tuple[str, dict[str, str]]:
    """Return the remote to use from the config text, and any form errors."""
    try:
        remotes = parse_remotes(text)
    except configparser.Error:
        return remote, {CONF_RCLONE_CONFIG: "invalid_config"}
    if not remotes:
        return remote, {CONF_RCLONE_CONFIG: "no_remotes"}
    if not remote:
        if len(remotes) > 1:
            return remote, {CONF_REMOTE: "remote_required"}
        return remotes[0], {}
    if remote not in remotes:
        return remote, {CONF_REMOTE: "remote_not_found"}
    return remote, {}


def location_schema(config_required: bool) -> vol.Schema:
    """Return the form for the config, remote and folder."""
    config_key = vol.Required if config_required else vol.Optional
    return vol.Schema(
        {
            config_key(CONF_RCLONE_CONFIG): TextSelector(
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


USER_SCHEMA = location_schema(config_required=True)
# Left empty, the config already stored is kept. It holds credentials, so
# it isn't shown again.
RECONFIGURE_SCHEMA = location_schema(config_required=False)
REAUTH_SCHEMA = vol.Schema(
    {vol.Required(CONF_RCLONE_CONFIG): TextSelector(TextSelectorConfig(multiline=True))}
)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
MULTILINE = TextSelector(TextSelectorConfig(multiline=True))
ADVANCED = section(
    vol.Schema({vol.Optional(CONF_RCLONE_PATH, default=""): str}),
    {"collapsed": True},
)
FOLDER_AND_ADVANCED = {
    vol.Required(CONF_PATH, default=DEFAULT_PATH): str,
    vol.Required(SECTION_ADVANCED): ADVANCED,
}

GUIDED_SCHEMAS = {
    SFTP: vol.Schema(
        {
            vol.Required("host"): str,
            vol.Required("port", default=22): NumberSelector(
                NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
            ),
            vol.Required("username"): str,
            vol.Optional("password"): PASSWORD,
            vol.Optional("private_key"): MULTILINE,
            vol.Optional("key_passphrase"): PASSWORD,
            vol.Optional(CONF_HOST_KEY): MULTILINE,
            **FOLDER_AND_ADVANCED,
        }
    ),
    WEBDAV: vol.Schema(
        {
            vol.Required("url"): TextSelector(
                TextSelectorConfig(type=TextSelectorType.URL)
            ),
            vol.Required("vendor", default="other"): SelectSelector(
                SelectSelectorConfig(
                    options=WEBDAV_VENDORS, translation_key="webdav_vendor"
                )
            ),
            vol.Optional("username"): str,
            vol.Optional("password"): PASSWORD,
            **FOLDER_AND_ADVANCED,
        }
    ),
    S3: vol.Schema(
        {
            vol.Required("provider", default="Other"): SelectSelector(
                SelectSelectorConfig(
                    options=S3_PROVIDERS,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("access_key_id"): str,
            vol.Required("secret_access_key"): PASSWORD,
            vol.Optional("endpoint"): str,
            vol.Optional("region"): str,
            # The bucket is the first part of the folder.
            vol.Required(CONF_PATH): str,
            vol.Required(SECTION_ADVANCED): ADVANCED,
        }
    ),
    FILEN: vol.Schema(
        {
            vol.Required("email"): str,
            vol.Required("password"): PASSWORD,
            vol.Required("api_key"): PASSWORD,
            **FOLDER_AND_ADVANCED,
        }
    ),
    TOKEN: vol.Schema(
        {
            vol.Required("provider", default="dropbox"): SelectSelector(
                SelectSelectorConfig(
                    options=list(TOKEN_BACKENDS), translation_key="token_provider"
                )
            ),
            # It holds a refresh token. A password field drops the line breaks
            # of a pasted `rclone authorize` output; read_token copes with that.
            vol.Required("token"): PASSWORD,
            **FOLDER_AND_ADVANCED,
        }
    ),
}


# A form that's shown again after an error comes back with these left empty.
SECRETS = {
    CONF_RCLONE_CONFIG,
    "api_key",
    "key_passphrase",
    "password",
    "private_key",
    "secret_access_key",
    "token",
}


def without_secrets(user_input: dict[str, Any] | None) -> dict[str, Any]:
    """Return the values from a form that can be sent back to it."""
    return {k: v for k, v in (user_input or {}).items() if k not in SECRETS}


def read_location(user_input: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return the config text, remote, folder and rclone path from a form."""
    text = user_input.get(CONF_RCLONE_CONFIG, "").strip()
    remote = user_input.get(CONF_REMOTE, "").strip().removesuffix(":")
    path = user_input[CONF_PATH].strip()
    # "/" stays: on SFTP it's the server's root, not the user's home.
    path = path.rstrip("/") or path[:1]
    rclone_path = user_input.get(SECTION_ADVANCED, {}).get(CONF_RCLONE_PATH, "").strip()
    return text + "\n" if text else "", remote, path, rclone_path


def location_data(
    text: str, remote: str, path: str, rclone_path: str
) -> dict[str, str]:
    """Return config entry data for a checked location."""
    data = {CONF_RCLONE_CONFIG: text, CONF_REMOTE: remote, CONF_PATH: path}
    if rclone_path:
        data[CONF_RCLONE_PATH] = rclone_path
    return data


NEXTCLOUD_URL = "https://cloud.example.com/remote.php/dav/files/USERNAME"


class RcloneConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add an rclone remote as a backup location."""

    VERSION = 1

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how to set up the remote."""
        return self.async_show_menu(
            step_id="user", menu_options=["paste", SFTP, WEBDAV, S3, FILEN, TOKEN]
        )

    async def async_step_paste(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the remote's config and the folder to use."""
        errors: dict[str, str] = {}
        placeholders = {"version": RCLONE_VERSION, "error": ""}

        if user_input is not None:
            text, remote, path, rclone_path = read_location(user_input)
            remote, errors = choose_remote(text, remote)
            if not errors:
                result = await self._async_add_location(text, remote, path, rclone_path)
                if not isinstance(result, tuple):
                    return result
                errors["base"], placeholders["error"] = result

        return self.async_show_form(
            step_id="paste",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, without_secrets(user_input)
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_sftp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up an SFTP server."""
        return await self._async_step_guided(SFTP, user_input)

    async def async_step_webdav(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up a WebDAV server."""
        return await self._async_step_guided(WEBDAV, user_input)

    async def async_step_s3(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up an S3-compatible service."""
        return await self._async_step_guided(S3, user_input)

    async def async_step_filen(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up a Filen account."""
        return await self._async_step_guided(FILEN, user_input)

    async def async_step_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up a remote from a token printed by rclone authorize."""
        return await self._async_step_guided(TOKEN, user_input)

    async def _async_step_guided(
        self, kind: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Build the remote's config from a form, then check and add it."""
        errors: dict[str, str] = {}
        placeholders = {
            "version": RCLONE_VERSION,
            "error": "",
            # hassfest keeps URLs out of the translation strings.
            "nextcloud_url": NEXTCLOUD_URL,
        }

        if user_input is not None:
            _, _, path, rclone_path = read_location(user_input)
            try:
                host_keys = parse_host_keys(user_input.get(CONF_HOST_KEY, ""))
                binary = await async_get_rclone_binary(self.hass, rclone_path or None)
                remote, text = await BUILDERS[kind](binary, user_input)
            except HostKeyError:
                errors[CONF_HOST_KEY] = "invalid_host_key"
            except RcloneBinaryError as err:
                errors["base"], placeholders["error"] = "rclone_unavailable", str(err)
            except RcloneError as err:
                errors["base"], placeholders["error"] = "cannot_connect", err.reason
            except GuidedError as err:
                errors[err.field] = err.key
            else:
                result = await self._async_add_location(
                    text, remote, path, rclone_path, host_keys
                )
                if not isinstance(result, tuple):
                    return result
                errors["base"], placeholders["error"] = result

        return self.async_show_form(
            step_id=kind,
            data_schema=self.add_suggested_values_to_schema(
                GUIDED_SCHEMAS[kind], without_secrets(user_input)
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_add_location(
        self,
        text: str,
        remote: str,
        path: str,
        rclone_path: str,
        host_keys: Sequence[str] = (),
    ) -> ConfigFlowResult | tuple[str, str]:
        """Check the remote and create the entry, or return an error."""
        self._async_abort_entries_match({CONF_REMOTE: remote, CONF_PATH: path})
        result = await async_check_remote(
            self.hass, text, remote, path, rclone_path, host_keys=host_keys
        )
        if isinstance(result, tuple):
            return result
        return self.async_create_entry(
            title=f"{remote}:{path}",
            data=location_data(result, remote, path, rclone_path),
            options={CONF_HOST_KEY: "\n".join(host_keys)} if host_keys else {},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start asking for fresh credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the remote's config again, with working credentials."""
        entry = self._get_reauth_entry()
        remote = entry.data[CONF_REMOTE]
        errors: dict[str, str] = {}
        placeholders = {"remote": remote, "error": ""}

        if user_input is not None:
            text = user_input[CONF_RCLONE_CONFIG].strip() + "\n"
            remote, errors = choose_remote(text, remote)
            if not errors and location_busy(entry):
                errors["base"] = "transfer_in_progress"
            if not errors:
                result = await async_check_remote(
                    self.hass,
                    text,
                    remote,
                    entry.data[CONF_PATH],
                    entry.data.get(CONF_RCLONE_PATH),
                    entry_flags(entry.options),
                    entry_host_keys(entry.options),
                )
                if isinstance(result, tuple):
                    errors["base"], placeholders["error"] = result
                elif location_busy(entry):
                    # A backup started while the remote was being checked.
                    errors["base"] = "transfer_in_progress"
                else:
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_RCLONE_CONFIG: result}
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the config, remote, folder or rclone binary of a location."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders = {"version": RCLONE_VERSION, "error": ""}

        if user_input is not None:
            text, remote, path, rclone_path = read_location(user_input)
            text = text or entry.data[CONF_RCLONE_CONFIG]
            remote, errors = choose_remote(text, remote)
            if not errors and any(
                other.data[CONF_REMOTE] == remote and other.data[CONF_PATH] == path
                for other in self._async_current_entries(include_ignore=False)
                if other.entry_id != entry.entry_id
            ):
                errors["base"] = "already_configured"
            if not errors and location_busy(entry):
                errors["base"] = "transfer_in_progress"
            if not errors:
                result = await async_check_remote(
                    self.hass,
                    text,
                    remote,
                    path,
                    rclone_path,
                    entry_flags(entry.options),
                    entry_host_keys(entry.options),
                )
                if isinstance(result, tuple):
                    errors["base"], placeholders["error"] = result
                elif location_busy(entry):
                    errors["base"] = "transfer_in_progress"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        title=f"{remote}:{path}",
                        data=location_data(result, remote, path, rclone_path),
                    )
            user_input = without_secrets(user_input)
        else:
            user_input = {
                CONF_REMOTE: entry.data[CONF_REMOTE],
                CONF_PATH: entry.data[CONF_PATH],
                SECTION_ADVANCED: {
                    CONF_RCLONE_PATH: entry.data.get(CONF_RCLONE_PATH, "")
                },
            }

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                RECONFIGURE_SCHEMA, user_input
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: RcloneConfigEntry) -> RcloneOptionsFlow:
        """Return the options flow."""
        return RcloneOptionsFlow()


def options_schema(sftp: bool) -> vol.Schema:
    """Return the options form, with the host key only for SFTP locations."""
    fields: dict[Any, Any] = {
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
    if sftp:
        fields[vol.Optional(CONF_HOST_KEY)] = MULTILINE
    return vol.Schema(fields)


class RcloneOptionsFlow(OptionsFlowWithReload):
    """Tune how rclone talks to the remote."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for extra flags and the stall timeout."""
        errors: dict[str, str] = {}
        placeholders = {"flag": "", "error": ""}

        sftp = has_sftp(self.config_entry.data[CONF_RCLONE_CONFIG])
        if user_input is not None:
            text = user_input.get(CONF_EXTRA_FLAGS, "").strip()
            flags: list[str] | None = None
            host_keys: list[str] = []
            try:
                flags = parse_flags(text)
            except FlagError as err:
                errors[CONF_EXTRA_FLAGS] = err.key
                placeholders["flag"] = err.flag
            try:
                host_keys = parse_host_keys(user_input.get(CONF_HOST_KEY, ""))
            except HostKeyError:
                errors[CONF_HOST_KEY] = "invalid_host_key"
            # Saving reloads the location.
            if flags is not None and location_busy(self.config_entry):
                errors["base"] = "transfer_in_progress"
            if flags is not None and not errors:
                # rclone checks the values, such as a --bwlimit it can't parse,
                # and that the server has one of the host keys.
                result = await self._async_check_options(flags, host_keys)
                if isinstance(result, tuple):
                    errors["base"], placeholders["error"] = result
                elif location_busy(self.config_entry):
                    errors["base"] = "transfer_in_progress"
                else:
                    options: dict[str, Any] = {
                        CONF_EXTRA_FLAGS: text,
                        CONF_STALL_TIMEOUT: int(user_input[CONF_STALL_TIMEOUT]),
                    }
                    if host_keys:
                        options[CONF_HOST_KEY] = "\n".join(host_keys)
                    return self.async_create_entry(data=options)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                options_schema(sftp), user_input or self.config_entry.options
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_check_options(
        self, flags: list[str], host_keys: list[str]
    ) -> str | tuple[str, str]:
        entry = self.config_entry
        rclone: Rclone | None = getattr(entry, "runtime_data", None)
        if rclone is None:
            data = entry.data
            return await async_check_remote(
                self.hass,
                data[CONF_RCLONE_CONFIG],
                data[CONF_REMOTE],
                data[CONF_PATH],
                data.get(CONF_RCLONE_PATH),
                flags,
                host_keys,
            )
        # Through the location's own config file, so a token refreshed now
        # is stored with the entry, as any other run's would be.
        check = rclone.with_options(flags, host_keys)
        try:
            await check.mkdir()
            await check.list_files()
        except RcloneError as err:
            return connect_error(err)
        return ""


def location_busy(entry: ConfigEntry) -> bool:
    """Return True if a backup is being uploaded, downloaded or deleted there."""
    # Its config is about to be replaced and the location reloaded, and an
    # operation half on the old remote and half on the new one would leave
    # neither with the backup.
    rclone: Rclone | None = getattr(entry, "runtime_data", None)
    return rclone is not None and rclone.active_operations > 0

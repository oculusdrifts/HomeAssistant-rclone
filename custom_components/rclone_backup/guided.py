"""Build rclone config from a form, for backends that don't need a browser.

The result is the same text `rclone config show` would print, so it's stored
and used exactly like pasted config.
"""

from collections.abc import Mapping
import configparser
import io
import json
import re

from .rclone import obscure

# Menu entries and the rclone backend each one creates.
SFTP = "sftp"
WEBDAV = "webdav"
S3 = "s3"
FILEN = "filen"
TOKEN = "token"

WEBDAV_VENDORS = ["nextcloud", "owncloud", "fastmail", "other"]
S3_PROVIDERS = [
    "AWS",
    "Cloudflare",
    "Wasabi",
    "IDrive",
    "Scaleway",
    "DigitalOcean",
    "Minio",
    "Other",
]

# Backends whose config is just a token from `rclone authorize`. OneDrive
# and Google Drive also need choices made against their APIs (which drive,
# whose client ID), so they're set up with rclone config and pasted instead.
TOKEN_BACKENDS = {
    "dropbox": {"type": "dropbox"},
    "box": {"type": "box"},
    "pcloud": {"type": "pcloud", "hostname": "api.pcloud.com"},
    "pcloud_eu": {"type": "pcloud", "hostname": "eapi.pcloud.com"},
}

_NAME_CHARS = re.compile(r"[^A-Za-z0-9_.@+-]+")


class GuidedError(ValueError):
    """A form value can't be turned into rclone config."""

    def __init__(self, field: str, key: str) -> None:
        """Keep the field and the translation key of the error."""
        super().__init__(f"{field}: {key}")
        self.field = field
        self.key = key


def remote_name(*parts: str) -> str:
    """Return a remote name made from parts such as a backend and a host."""
    name = "-".join(_NAME_CHARS.sub("-", part).strip("-") for part in parts if part)
    return name or "remote"


def to_config(name: str, settings: Mapping[str, str]) -> str:
    """Return one remote's config in rclone.conf format."""
    for value in settings.values():
        # A line break would end the value early and start a new setting.
        if "\n" in value or "\r" in value:
            raise GuidedError("base", "invalid_value")
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser[name] = {key: value for key, value in settings.items() if value != ""}
    out = io.StringIO()
    parser.write(out)
    return out.getvalue().rstrip("\n") + "\n"


def read_token(text: str) -> str:
    """Return the token JSON from what `rclone authorize` printed."""
    # rclone wraps the token in "Paste the following ... --->" lines.
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        raise GuidedError("token", "invalid_token")
    try:
        token = json.loads(text[start : end + 1])
    except ValueError as err:
        raise GuidedError("token", "invalid_token") from err
    if not isinstance(token, dict) or not token.get("access_token"):
        raise GuidedError("token", "invalid_token")
    return json.dumps(token, separators=(",", ":"))


async def sftp_config(binary: str, form: Mapping[str, str]) -> tuple[str, str]:
    """Return the remote name and config for an SFTP server."""
    host = form["host"].strip()
    key = form.get("private_key", "").strip()
    password = form.get("password", "")
    if not password and not key:
        raise GuidedError("base", "credentials_required")
    settings = {
        "type": "sftp",
        "host": host,
        "port": str(int(form.get("port") or 22)),
        "user": form["username"].strip(),
        "pass": await obscure(binary, password) if password else "",
        # rclone reads key_pem with its line breaks written as \n.
        "key_pem": key.replace("\r\n", "\n").replace("\n", "\\n") if key else "",
        "key_file_pass": (
            await obscure(binary, form["key_passphrase"])
            if key and form.get("key_passphrase")
            else ""
        ),
    }
    name = remote_name("sftp", host)
    return name, to_config(name, settings)


async def webdav_config(binary: str, form: Mapping[str, str]) -> tuple[str, str]:
    """Return the remote name and config for a WebDAV server."""
    url = form["url"].strip()
    match = re.match(r"https?://([^/:?#]+)", url)
    if match is None:
        raise GuidedError("url", "invalid_url")
    password = form.get("password", "")
    settings = {
        "type": "webdav",
        "url": url,
        "vendor": form.get("vendor") or "other",
        "user": form.get("username", "").strip(),
        "pass": await obscure(binary, password) if password else "",
    }
    name = remote_name("webdav", match.group(1))
    return name, to_config(name, settings)


async def s3_config(binary: str, form: Mapping[str, str]) -> tuple[str, str]:
    """Return the remote name and config for an S3-compatible service."""
    provider = form.get("provider") or "Other"
    settings = {
        "type": "s3",
        "provider": provider,
        # S3 keys are stored as they are, not obscured.
        "access_key_id": form["access_key_id"].strip(),
        "secret_access_key": form["secret_access_key"].strip(),
        "endpoint": form.get("endpoint", "").strip(),
        "region": form.get("region", "").strip(),
    }
    if provider == "Cloudflare":
        # An R2 token limited to some buckets can't create or check buckets,
        # so rclone mustn't try. The bucket has to exist already.
        settings["region"] = settings["region"] or "auto"
        settings["no_check_bucket"] = "true"
    name = remote_name("s3", provider.lower())
    return name, to_config(name, settings)


async def filen_config(binary: str, form: Mapping[str, str]) -> tuple[str, str]:
    """Return the remote name and config for a Filen account."""
    settings = {
        "type": "filen",
        "email": form["email"].strip(),
        "password": await obscure(binary, form["password"]),
        "api_key": await obscure(binary, form["api_key"].strip()),
    }
    return "filen", to_config("filen", settings)


async def token_config(binary: str, form: Mapping[str, str]) -> tuple[str, str]:
    """Return the remote name and config from a token printed by rclone authorize."""
    provider = form["provider"]
    settings = {**TOKEN_BACKENDS[provider], "token": read_token(form["token"])}
    name = remote_name(provider)
    return name, to_config(name, settings)


BUILDERS = {
    SFTP: sftp_config,
    WEBDAV: webdav_config,
    S3: s3_config,
    FILEN: filen_config,
    TOKEN: token_config,
}

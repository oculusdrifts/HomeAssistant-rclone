"""Check the extra rclone flags an entry may set.

Only flags that tune how rclone talks to the remote are allowed. Anything that
could change which config file, binary, log or cache rclone uses, or make it
run a command, is refused.
"""

import re
import shlex

# Global flags that take a value.
VALUE_FLAGS = frozenset(
    {
        "bind",
        "buffer-size",
        "bwlimit",
        "contimeout",
        "expect-continue-timeout",
        "low-level-retries",
        "max-connections",
        "timeout",
        "tpslimit",
        "tpslimit-burst",
        "user-agent",
    }
)

# Global flags that are on or off.
BOOL_FLAGS = frozenset({"disable-http2"})

# Backend flags such as --drime-chunk-size or --s3-upload-concurrency.
_BACKEND_VALUE_FLAG = re.compile(
    r"[a-z0-9]+-(?:chunk-size|upload-cutoff|upload-concurrency|pacer-min-sleep)"
)
_BACKEND_BOOL_FLAG = re.compile(r"[a-z0-9]+-hard-delete")

_BOOL_VALUES = frozenset({"true", "false"})


class FlagError(ValueError):
    """A flag isn't allowed or is missing its value."""

    def __init__(self, key: str, flag: str) -> None:
        """Keep the translation key and the offending flag."""
        super().__init__(f"{key}: {flag}")
        self.key = key
        self.flag = flag


def _takes_value(name: str) -> bool | None:
    if name in VALUE_FLAGS or _BACKEND_VALUE_FLAG.fullmatch(name):
        return True
    if name in BOOL_FLAGS or _BACKEND_BOOL_FLAG.fullmatch(name):
        return False
    return None


def parse_flags(text: str) -> list[str]:
    """Return the flags in text as --name=value arguments, or raise FlagError.

    Accepts --name value, --name=value, and bare --name for on/off flags.
    """
    try:
        tokens = shlex.split(text)
    except ValueError as err:
        raise FlagError("invalid_flags", str(err)) from err

    flags: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("--") or len(token) == 2:
            raise FlagError("flag_not_allowed", token)
        name, has_value, value = token[2:].partition("=")
        takes_value = _takes_value(name)
        if takes_value is None:
            raise FlagError("flag_not_allowed", f"--{name}")

        if takes_value:
            if not has_value:
                if index == len(tokens) or tokens[index].startswith("--"):
                    raise FlagError("flag_needs_value", f"--{name}")
                value = tokens[index]
                index += 1
            if not value:
                raise FlagError("flag_needs_value", f"--{name}")
            flags.append(f"--{name}={value}")
        elif has_value:
            if value.lower() not in _BOOL_VALUES:
                raise FlagError("flag_needs_value", f"--{name}")
            flags.append(f"--{name}={value.lower()}")
        else:
            flags.append(f"--{name}=true")
    return flags

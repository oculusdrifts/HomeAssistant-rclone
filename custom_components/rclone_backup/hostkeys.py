"""SFTP host keys, pinned through a known_hosts file for rclone."""

import base64
import binascii
import configparser
import hashlib
import itertools
import struct

# Key types, and the host key algorithms that check each one. rclone's SSH
# client asks for its own choice of algorithm unless told, and a server
# that answers with a key type the file doesn't list counts as a mismatch.
ALGORITHMS = {
    "ssh-ed25519": ("ssh-ed25519",),
    "ecdsa-sha2-nistp256": ("ecdsa-sha2-nistp256",),
    "ecdsa-sha2-nistp384": ("ecdsa-sha2-nistp384",),
    "ecdsa-sha2-nistp521": ("ecdsa-sha2-nistp521",),
    "ssh-rsa": ("rsa-sha2-512", "rsa-sha2-256"),
}


class HostKeyError(ValueError):
    """A line of the host key text isn't a public key."""


def parse_host_keys(text: str) -> list[str]:
    """Return each public key in the text as "<type> <base64>".

    Takes what ssh-keyscan prints, known_hosts lines, or a server's .pub
    file: the key type and the key after it are picked out of each line.
    Lines starting with # are skipped.
    """
    keys: list[str] = []
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        for kind, blob in itertools.pairwise(fields):
            if kind in ALGORITHMS:
                if not _is_key(kind, blob):
                    raise HostKeyError(line.strip())
                if (key := f"{kind} {blob}") not in keys:
                    keys.append(key)
                break
        else:
            raise HostKeyError(line.strip())
    return keys


def _is_key(kind: str, blob: str) -> bool:
    # The key data starts with its own type, as a length-prefixed string.
    try:
        data = base64.b64decode(blob, validate=True)
    except binascii.Error:
        return False
    if len(data) < 4:
        return False
    (length,) = struct.unpack(">I", data[:4])
    return data[4 : 4 + length] == kind.encode()


def _sftp_remotes(config: str) -> list[configparser.SectionProxy]:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(config)
    except configparser.Error:
        return []
    return [
        parser[name] for name in parser.sections() if parser[name].get("type") == "sftp"
    ]


def has_sftp(config: str) -> bool:
    """Return True if rclone config has an SFTP remote."""
    return bool(_sftp_remotes(config))


def sftp_ports(config: str) -> list[str]:
    """Return the ports of the SFTP remotes in rclone config, or ["22"]."""
    ports = {remote.get("port") or "22" for remote in _sftp_remotes(config)}
    return sorted(ports) or ["22"]


def known_hosts(config: str, keys: list[str]) -> str:
    """Return a known_hosts file accepting the keys from any host.

    The file belongs to one location, so it doesn't need to name the server,
    but its patterns have to name the port.
    """
    lines = [
        f"{'*' if port == '22' else f'[*]:{port}'} {key}"
        for port in sftp_ports(config)
        for key in keys
    ]
    return "\n".join(lines) + "\n"


def host_key_algorithms(keys: list[str]) -> str:
    """Return the algorithms to ask the server for, in the keys' order."""
    algorithms: list[str] = []
    for key in keys:
        for algorithm in ALGORITHMS[key.split()[0]]:
            if algorithm not in algorithms:
                algorithms.append(algorithm)
    return " ".join(algorithms)


def digest(text: str) -> str:
    """Return a short digest of a known_hosts file, for its file name."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]

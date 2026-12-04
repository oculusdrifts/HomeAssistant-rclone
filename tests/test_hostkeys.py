"""Tests for pinning SFTP host keys."""

import base64
import struct

import pytest

from custom_components.rclone_backup.hostkeys import (
    HostKeyError,
    has_sftp,
    host_key_algorithms,
    known_hosts,
    parse_host_keys,
    sftp_ports,
)


def blob(kind: str) -> str:
    """Return key data that starts with its type, as real keys do."""
    data = struct.pack(">I", len(kind)) + kind.encode() + b"\x00" * 8
    return base64.b64encode(data).decode()


ED25519 = f"ssh-ed25519 {blob('ssh-ed25519')}"
RSA = f"ssh-rsa {blob('ssh-rsa')}"


def test_parse_host_keys_takes_what_people_paste() -> None:
    text = f"""# nas.local:22 SSH-2.0-OpenSSH_9.6
nas.local {ED25519}
[nas.local]:2222 {RSA}
{ED25519} root@nas

"""
    assert parse_host_keys(text) == [ED25519, RSA]
    assert parse_host_keys("") == []


@pytest.mark.parametrize(
    "text",
    [
        "not a key",
        "ssh-ed25519",
        "ssh-ed25519 !!!",
        "ssh-ed25519 AAAA",
        f"ssh-ed25519 {blob('ssh-rsa')}",
        f"ssh-dss {blob('ssh-dss')}",
    ],
)
def test_parse_host_keys_refuses(text: str) -> None:
    with pytest.raises(HostKeyError):
        parse_host_keys(text)


def test_known_hosts_names_each_port() -> None:
    config = (
        "[a]\ntype = sftp\nhost = h\nport = 2222\n"
        "[b]\ntype = sftp\nhost = g\n"
        "[c]\ntype = local\n"
    )
    assert has_sftp(config)
    assert sftp_ports(config) == ["22", "2222"]
    assert known_hosts(config, [ED25519]) == f"* {ED25519}\n[*]:2222 {ED25519}\n"


@pytest.mark.parametrize("config", ["[c]\ntype = local\n", "not config"])
def test_no_sftp_remote(config: str) -> None:
    assert not has_sftp(config)
    assert sftp_ports(config) == ["22"]


def test_host_key_algorithms_follow_the_keys() -> None:
    assert host_key_algorithms([RSA, ED25519, RSA]) == (
        "rsa-sha2-512 rsa-sha2-256 ssh-ed25519"
    )

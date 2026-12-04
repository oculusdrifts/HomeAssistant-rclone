"""Tests for the extra flag allow-list."""

import pytest

from custom_components.rclone_backup.flags import FlagError, parse_flags


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", []),
        ("--bwlimit 2M", ["--bwlimit=2M"]),
        ("--bwlimit=2M --tpslimit 4", ["--bwlimit=2M", "--tpslimit=4"]),
        ("--bwlimit '08:00,512k 19:00,10M'", ["--bwlimit=08:00,512k 19:00,10M"]),
        ("--drime-chunk-size 16M", ["--drime-chunk-size=16M"]),
        ("--s3-upload-concurrency=8", ["--s3-upload-concurrency=8"]),
        ("--disable-http2", ["--disable-http2=true"]),
        ("--drime-hard-delete=False", ["--drime-hard-delete=false"]),
    ],
)
async def test_allowed(text: str, expected: list[str]) -> None:
    assert parse_flags(text) == expected


@pytest.mark.parametrize(
    ("text", "key", "flag"),
    [
        ("--config /tmp/other.conf", "flag_not_allowed", "--config"),
        ("--password-command=id", "flag_not_allowed", "--password-command"),
        ("--log-file /config/x", "flag_not_allowed", "--log-file"),
        ("--cache-dir=/tmp", "flag_not_allowed", "--cache-dir"),
        ("--rc", "flag_not_allowed", "--rc"),
        ("-v", "flag_not_allowed", "-v"),
        ("2M", "flag_not_allowed", "2M"),
        ("--", "flag_not_allowed", "--"),
        ("--bwlimit", "flag_needs_value", "--bwlimit"),
        ("--bwlimit --tpslimit 4", "flag_needs_value", "--bwlimit"),
        ("--bwlimit=", "flag_needs_value", "--bwlimit"),
        ("--disable-http2=yes", "flag_needs_value", "--disable-http2"),
        ("--bwlimit '2M", "invalid_flags", "No closing quotation"),
    ],
)
async def test_refused(text: str, key: str, flag: str) -> None:
    with pytest.raises(FlagError) as excinfo:
        parse_flags(text)
    assert excinfo.value.key == key
    assert excinfo.value.flag == flag

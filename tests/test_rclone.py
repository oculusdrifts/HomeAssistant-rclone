"""Tests for the rclone command wrapper."""

import asyncio
from collections.abc import AsyncIterator
import os
from pathlib import Path
import time

import pytest

from custom_components.rclone_backup.rclone import Rclone, RcloneError, last_log_line


def make_rclone(binary: str, tmp_path: Path, root: str, **kwargs) -> Rclone:
    rclone = Rclone(binary, tmp_path / "rclone.conf", "local", root, **kwargs)
    rclone.write_config("[local]\ntype = local\n")
    return rclone


async def chunked(data: bytes, size: int = 7000) -> AsyncIterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


@pytest.mark.parametrize(
    ("root", "name", "expected"),
    [
        ("Backups", "", "remote:Backups"),
        ("Backups/", "a.tar", "remote:Backups/a.tar"),
        ("", "a.tar", "remote:a.tar"),
        ("", "", "remote:"),
        ("/srv/backups", "a.tar", "remote:/srv/backups/a.tar"),
    ],
)
async def test_remote_path(root: str, name: str, expected: str, tmp_path: Path) -> None:
    rclone = Rclone("rclone", tmp_path / "rclone.conf", "remote", root)
    assert rclone.remote_path(name) == expected


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("2026/12/04 10:00:00 ERROR : a.tar: failed\n", "a.tar: failed"),
        (
            "2026/12/04 10:00:00 NOTICE: first\n2026/12/04 10:00:01 CRITICAL: last\n",
            "last",
        ),
        ("plain message\n\n", "plain message"),
        (
            "Error: unknown flag: --x\nUsage:\n  rclone mkdir remote:path [flags]\n",
            "unknown flag: --x",
        ),
        ("", ""),
    ],
)
async def test_last_log_line(stderr: str, expected: str) -> None:
    assert last_log_line(stderr) == expected


@pytest.mark.parametrize(
    ("stderr", "auth_failed"),
    [
        # Messages rclone 1.76.0 printed for rejected credentials.
        (
            'CRITICAL: Failed to create file system for "w:": read metadata failed: '
            "401 Unauthorized: 401 Unauthorized",
            True,
        ),
        (
            "ERROR : error listing: operation error S3: ListObjectsV2, https response "
            "error StatusCode: 403, api error InvalidAccessKeyId: The Access Key Id "
            "you provided does not exist in our records.",
            True,
        ),
        ("ERROR : api error SignatureDoesNotMatch: The request signature", True),
        ("ERROR : error listing: invalid_access_token/", True),
        (
            "CRITICAL: couldn't list files: pcloud error: Invalid 'access_token' "
            "provided. (2094)",
            True,
        ),
        (
            "CRITICAL: couldn't fetch token: invalid_grant: maybe token expired? - "
            'try refreshing with "rclone config reconnect drive:"',
            True,
        ),
        (
            "getMasterKeys: failed to get master keys: response error: Invalid API "
            "key. invalid_params",
            True,
        ),
        # And ones that mean the remote couldn't be reached.
        (
            'read metadata failed: Propfind "http://127.0.0.1:18099/x": dial tcp '
            "127.0.0.1:18099: connect: connection refused",
            False,
        ),
        ("dial tcp: lookup no-such-host.invalid on 10.0.0.1:53: no such host", False),
        (
            'couldn\'t fetch token: Post "https://oauth2.googleapis.com/token": dial '
            "tcp: i/o timeout: maybe token expired? - try refreshing",
            False,
        ),
        ("NewFs: couldn't connect SSH: dial tcp 127.0.0.1:22: i/o timeout", False),
    ],
)
async def test_auth_failed(stderr: str, auth_failed: bool) -> None:
    assert RcloneError("lsjson", 1, stderr).auth_failed is auth_failed


async def test_upload_download_round_trip(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()
    data = os.urandom(250_000)
    progress: list[int] = []

    await rclone.upload("backup.tar", chunked(data), len(data), progress.append)

    assert (tmp_path / "remote" / "backup.tar").read_bytes() == data
    assert progress[-1] == len(data)
    assert progress == sorted(progress)
    received = b"".join([chunk async for chunk in rclone.download("backup.tar")])
    assert received == data


async def test_upload_wrong_size_fails(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()
    data = os.urandom(50_000)

    with pytest.raises(RcloneError):
        await rclone.upload("backup.tar", chunked(data), len(data) + 100)


async def test_upload_stops_rclone_when_source_fails(
    rclone_binary: str, tmp_path: Path
) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()

    async def failing() -> AsyncIterator[bytes]:
        yield b"x" * 1000
        raise RuntimeError("stream broke")

    with pytest.raises(RuntimeError, match="stream broke"):
        await rclone.upload("backup.tar", failing(), 5000)
    assert not (tmp_path / "remote" / "backup.tar").exists()


async def test_download_missing_file(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()

    with pytest.raises(RcloneError) as excinfo:
        async for _ in rclone.download("missing.tar"):
            pass
    assert excinfo.value.not_found


async def test_download_closed_early(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()
    (tmp_path / "remote" / "big.tar").write_bytes(os.urandom(1_000_000))

    stream = rclone.download("big.tar")
    assert await anext(stream)
    await stream.aclose()


async def test_files_round_trip(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()

    await rclone.write_file("one.metadata.json", b'{"n": 1}')
    await rclone.write_file("two.metadata.json", b'{"n": 2}')
    await rclone.write_file("other.txt", b"ignored")

    names = sorted(file["Name"] for file in await rclone.list_files())
    assert names == ["one.metadata.json", "other.txt", "two.metadata.json"]
    contents = sorted(await rclone.read_files("*.metadata.json"))
    assert contents == [b'{"n": 1}', b'{"n": 2}']

    await rclone.delete_file("one.metadata.json")
    assert await rclone.read_files("*.metadata.json") == [b'{"n": 2}']


async def test_missing_folder_lists_empty(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "nowhere"))

    assert await rclone.list_files() == []
    assert await rclone.read_files("*.metadata.json") == []


async def test_delete_missing_file(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()

    with pytest.raises(RcloneError) as excinfo:
        await rclone.delete_file("missing.tar")
    assert excinfo.value.not_found


async def test_unknown_backend(rclone_binary: str, tmp_path: Path) -> None:
    rclone = Rclone(rclone_binary, tmp_path / "rclone.conf", "bad", "x")
    rclone.write_config("[bad]\ntype = no-such-backend\n")

    with pytest.raises(RcloneError) as excinfo:
        await rclone.mkdir()
    assert "no-such-backend" in excinfo.value.reason


async def test_config_change_reported(rclone_binary: str, tmp_path: Path) -> None:
    changes: list[str] = []
    rclone = make_rclone(
        rclone_binary,
        tmp_path,
        str(tmp_path / "remote"),
        on_config_change=changes.append,
    )

    await rclone.mkdir()
    assert changes == []

    # Stand in for rclone saving a refreshed token.
    updated = "[local]\ntype = local\nnounc = true\n"
    (tmp_path / "rclone.conf").write_text(updated, encoding="utf-8")
    await rclone.list_files()

    assert changes == [updated]
    assert rclone.config_text == updated


@pytest.fixture
def stuck_rclone(tmp_path: Path) -> Rclone:
    """Return a wrapper whose rclone never reads, writes or exits."""
    script = tmp_path / "stuck-rclone"
    script.write_text("#!/bin/sh\nexec sleep 60\n")
    script.chmod(0o755)
    rclone = Rclone(
        str(script), tmp_path / "rclone.conf", "local", "x", stall_timeout=0.5
    )
    rclone.write_config("[local]\ntype = local\n")
    return rclone


async def test_stalled_upload_is_stopped(stuck_rclone: Rclone) -> None:
    # More than the pipe and transport buffers hold, so writing has to wait.
    data = os.urandom(2_000_000)
    started = time.monotonic()

    with pytest.raises(RcloneError, match="without progress"):
        await stuck_rclone.upload("backup.tar", chunked(data, 65_536), len(data))
    assert time.monotonic() - started < 10


async def test_stalled_download_is_stopped(stuck_rclone: Rclone) -> None:
    with pytest.raises(RcloneError, match="without progress"):
        async for _ in stuck_rclone.download("backup.tar"):
            pass


async def test_stalled_command_is_stopped(stuck_rclone: Rclone) -> None:
    with pytest.raises(RcloneError, match="without progress") as excinfo:
        await stuck_rclone.mkdir()
    assert excinfo.value.command == "mkdir"


async def test_slow_reader_is_not_a_stall(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(
        rclone_binary, tmp_path, str(tmp_path / "remote"), stall_timeout=0.5
    )
    await rclone.mkdir()
    data = os.urandom(300_000)
    (tmp_path / "remote" / "backup.tar").write_bytes(data)

    received = b""
    async for chunk in rclone.download("backup.tar"):
        received += chunk
        await asyncio.sleep(0.3)
    assert received == data


async def test_extra_args_are_passed(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(
        rclone_binary, tmp_path, str(tmp_path / "remote"), extra_args=["--no-such=1"]
    )

    with pytest.raises(RcloneError) as excinfo:
        await rclone.mkdir()
    assert excinfo.value.reason == "unknown flag: --no-such"


async def test_config_file_permissions(tmp_path: Path) -> None:
    rclone = Rclone("rclone", tmp_path / "sub" / "rclone.conf", "local", "x")
    rclone.write_config("[local]\ntype = local\n")

    assert (tmp_path / "sub" / "rclone.conf").stat().st_mode & 0o777 == 0o600
    rclone.remove_config()
    assert not (tmp_path / "sub" / "rclone.conf").exists()

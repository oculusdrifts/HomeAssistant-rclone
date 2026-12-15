"""Tests for the rclone command wrapper."""

import asyncio
from collections.abc import AsyncIterator
import os
from pathlib import Path
import tempfile
import threading
import time

import pytest

from custom_components.rclone_backup import rclone as rclone_module
from custom_components.rclone_backup.rclone import (
    FAIL_FAST_ARGS,
    Rclone,
    RcloneError,
    last_log_line,
    newer_tokens,
)

from .conftest import _obscure, other_host_key, server_host_key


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
        ("/", "a.tar", "remote:/a.tar"),
        ("/", "", "remote:/"),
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
        (
            "NOTICE: Failed to lsjson with 2 errors: last error was: error in "
            "ListJSON: operation error S3: ListObjectsV2, https response error "
            "StatusCode: 403, RequestID: , HostID: , api error AccessDenied: "
            "Access Denied",
            True,
        ),
        # The token works, it just isn't allowed to delete.
        (
            "ERROR : a.tar: Couldn't delete: operation error S3: DeleteObject, "
            "https response error StatusCode: 403, api error AccessDenied: Access "
            "Denied",
            False,
        ),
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
    assert rclone.active_transfers == 1
    await stream.aclose()
    assert rclone.active_transfers == 0


async def test_files_round_trip(
    rclone_binary: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()

    await rclone.write_file("one.metadata.json", b'{"n": 1}')
    await rclone.write_file("two.metadata.json", b'{"n": 2}')
    await rclone.write_file("other.txt", b"ignored")

    names = sorted(file["Name"] for file in await rclone.list_files())
    assert names == ["one.metadata.json", "other.txt", "two.metadata.json"]
    assert await rclone.read_files("*.metadata.json") == {
        "one.metadata.json": b'{"n": 1}',
        "two.metadata.json": b'{"n": 2}',
    }

    await rclone.delete_file("one.metadata.json")
    assert await rclone.read_files("*.metadata.json") == {
        "two.metadata.json": b'{"n": 2}'
    }
    # The temporary copies are gone.
    assert list(scratch.iterdir()) == []


async def test_missing_folder_lists_empty(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "nowhere"))

    assert await rclone.list_files() == []
    assert await rclone.read_files("*.metadata.json") == {}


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


async def test_readbacks_reach_the_entry_in_order(tmp_path: Path) -> None:
    # Two readbacks overlap: the first has read the file when rclone saves
    # a newer token, and the second reads that before the first hands on.
    changes: list[str] = []
    rclone = Rclone(
        "rclone", tmp_path / "rclone.conf", "r", "x", on_config_change=changes.append
    )
    loop = asyncio.get_running_loop()
    first_read = asyncio.Event()
    release = threading.Event()
    contents = ["older"]
    reads = 0

    class SlowFile:
        def read_text(self, encoding: str) -> str:
            nonlocal reads
            reads += 1
            text = contents[0]
            if reads == 1:
                loop.call_soon_threadsafe(first_read.set)
                release.wait(5)
            return text

    rclone._config_file = SlowFile()  # type: ignore[assignment]
    first = asyncio.create_task(rclone._check_config())
    await first_read.wait()
    contents[0] = "newer"
    second = asyncio.create_task(rclone._check_config())
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.gather(first, second)

    assert changes == ["older", "newer"]


async def test_retired_wrapper_hands_on_nothing(
    rclone_binary: str, tmp_path: Path
) -> None:
    changes: list[str] = []
    rclone = make_rclone(
        rclone_binary,
        tmp_path,
        str(tmp_path / "remote"),
        on_config_change=changes.append,
    )
    checker = rclone.with_options(["--checkers", "2"], [])
    rclone.retire()

    updated = "[local]\ntype = local\nnounc = true\n"
    (tmp_path / "rclone.conf").write_text(updated, encoding="utf-8")
    await rclone.list_files()
    await checker.list_files()

    assert changes == []
    # It still runs with the config on disk.
    assert rclone.config_text == updated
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
    # Each pause is under the stall timeout but together they're well over
    # it: only time spent waiting on rclone counts. The timeout leaves room
    # for rclone to start, which can take most of a second on a busy runner.
    rclone = make_rclone(
        rclone_binary, tmp_path, str(tmp_path / "remote"), stall_timeout=1.5
    )
    (tmp_path / "remote").mkdir()
    data = os.urandom(200_000)
    (tmp_path / "remote" / "backup.tar").write_bytes(data)

    received = b""
    pauses = 0
    async for chunk in rclone.download("backup.tar"):
        received += chunk
        await asyncio.sleep(0.6)
        pauses += 1
    assert received == data
    assert pauses * 0.6 > 1.5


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


async def test_bucket_exists(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    (tmp_path / "there").mkdir()

    assert await rclone.bucket_exists(str(tmp_path / "there"))
    assert not await rclone.bucket_exists(str(tmp_path / "missing"))


def fake_rclone(tmp_path: Path, body: str, **kwargs) -> tuple[Rclone, Path]:
    """Return a wrapper whose rclone is a shell script, and its log file."""
    log = tmp_path / "calls.log"
    script = tmp_path / "fake-rclone"
    script.write_text(
        f"#!/bin/sh\nLOG={log}\nCONF={tmp_path / 'rclone.conf'}\n{body}\n"
    )
    script.chmod(0o755)
    rclone = Rclone(str(script), tmp_path / "rclone.conf", "r", "x", **kwargs)
    rclone.write_config(OLD_CONFIG)
    return rclone, log


def token(expiry: str, refresh: str = "r1") -> str:
    return (
        f'{{"access_token":"a","token_type":"Bearer","refresh_token":"{refresh}",'
        f'"expiry":"{expiry}"}}'
    )


OLD_TOKEN = token("2026-12-04T10:00:00.123456789Z", "r1")
NEW_TOKEN = token("2026-12-04T11:00:00.987654321+01:00", "r2")
OLD_CONFIG = f"[r]\ntype = box\ntoken = {OLD_TOKEN}\n"
NEW_CONFIG = f"[r]\ntype = box\ntoken = {NEW_TOKEN}\n"


async def test_mkdir_folder_is_a_file(rclone_binary: str, tmp_path: Path) -> None:
    (tmp_path / "remote").write_bytes(b"x")
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))

    with pytest.raises(RcloneError, match="is a file not a directory") as excinfo:
        await rclone.mkdir()

    assert not excinfo.value.auth_failed


async def test_mkdir_s3_access_denied(tmp_path: Path) -> None:
    # What rclone 1.76.1 prints when R2 answers every request with a 403.
    rclone, _ = fake_rclone(
        tmp_path,
        """case "$*" in
*lsjson*) echo "NOTICE: Failed to lsjson with 2 errors: last error was: error in \
ListJSON: operation error S3: ListObjectsV2, https response error StatusCode: 403, \
RequestID: , HostID: , api error AccessDenied: Access Denied" >&2 ;;
*) echo 'CRITICAL: Failed to create file system for "r:x": is a file not a \
directory' >&2 ;;
esac
exit 1""",
    )

    with pytest.raises(RcloneError, match="AccessDenied") as excinfo:
        await rclone.mkdir()

    assert excinfo.value.auth_failed


async def test_short_commands_fail_fast(tmp_path: Path) -> None:
    rclone, log = fake_rclone(tmp_path, 'echo "$@" >> $LOG; cat > /dev/null')

    await rclone.mkdir()
    await rclone.upload("a.tar", chunked(b"x" * 10), 10)

    mkdir, rcat = log.read_text().splitlines()
    assert " ".join(FAIL_FAST_ARGS) + " mkdir" in mkdir
    # Transfers keep rclone's own retries; the stall timeout covers them.
    assert "--contimeout" not in rcat


async def test_short_command_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rclone_module, "COMMAND_TIMEOUT", 0.5)
    rclone, _ = fake_rclone(tmp_path, "exec sleep 60", stall_timeout=600)
    started = time.monotonic()

    with pytest.raises(RcloneError, match=r"after 0.5 seconds"):
        await rclone.list_files()
    assert time.monotonic() - started < 10


async def test_short_commands_run_one_at_a_time(tmp_path: Path) -> None:
    rclone, log = fake_rclone(
        tmp_path, "echo start >> $LOG; sleep 0.3; echo end >> $LOG; echo '[]'"
    )

    await asyncio.gather(rclone.list_files(), rclone.list_files(), rclone.mkdir())

    assert log.read_text().split() == ["start", "end"] * 3


async def test_retry_after_another_run_refreshed(tmp_path: Path) -> None:
    # The first run finds its refresh token already used: another rclone
    # refreshed it and saved the new token. The second run succeeds.
    changes: list[str] = []
    rclone, log = fake_rclone(
        tmp_path,
        f"""echo run >> $LOG
if [ $(wc -l < $LOG) -eq 1 ]; then
  printf '%s' '{NEW_CONFIG}' > $CONF
  echo "CRITICAL: couldn't fetch token: invalid_grant: maybe token expired?" >&2
  exit 1
fi
echo '[]'""",
        on_config_change=changes.append,
    )

    assert await rclone.list_files() == []

    assert log.read_text().split() == ["run", "run"]
    assert changes == [NEW_CONFIG]


async def test_rejected_credentials_without_refresh(tmp_path: Path) -> None:
    rclone, log = fake_rclone(
        tmp_path,
        """echo run >> $LOG
echo "CRITICAL: couldn't fetch token: invalid_grant: maybe token expired?" >&2
exit 1""",
    )

    with pytest.raises(RcloneError) as excinfo:
        await rclone.list_files()

    assert excinfo.value.auth_failed
    assert log.read_text().split() == ["run"]


async def test_transfer_rejected_after_another_run_refreshed(tmp_path: Path) -> None:
    rclone, _ = fake_rclone(
        tmp_path,
        f"""cat > /dev/null
printf '%s' '{NEW_CONFIG}' > $CONF
echo "ERROR : invalid_grant" >&2
exit 1""",
    )

    with pytest.raises(RcloneError) as excinfo:
        await rclone.upload("a.tar", chunked(b"x" * 10), 10)

    assert excinfo.value.credentials_rejected
    # The stored credentials are fine, so no new ones are asked for.
    assert not excinfo.value.auth_failed


async def test_token_kept_when_stopped(tmp_path: Path) -> None:
    changes: list[str] = []
    rclone, _ = fake_rclone(
        tmp_path,
        f"printf '%s' '{NEW_CONFIG}' > $CONF; exec sleep 60",
        on_config_change=changes.append,
        stall_timeout=0.5,
    )

    with pytest.raises(RcloneError, match="without progress"):
        async for _ in rclone.download("a.tar"):
            pass

    assert changes == [NEW_CONFIG]


@pytest.mark.parametrize(
    ("stored", "on_disk", "expected"),
    [
        # rclone refreshed the token and Home Assistant never read it back.
        (OLD_CONFIG, NEW_CONFIG, NEW_CONFIG),
        # A reauth stored a newer token than the file has.
        (NEW_CONFIG, OLD_CONFIG, NEW_CONFIG),
        (OLD_CONFIG, OLD_CONFIG, OLD_CONFIG),
        # Anything but the token differs: the stored config was changed on purpose.
        (OLD_CONFIG, NEW_CONFIG.replace("box", "onedrive"), OLD_CONFIG),
        (OLD_CONFIG, NEW_CONFIG + "[other]\ntype = local\n", OLD_CONFIG),
        (OLD_CONFIG, "not config", OLD_CONFIG),
        (OLD_CONFIG, "[r]\ntype = box\ntoken = {broken\n", OLD_CONFIG),
    ],
)
async def test_newer_tokens(stored: str, on_disk: str, expected: str) -> None:
    assert newer_tokens(stored, on_disk) == expected


async def test_read_files_skips_large_files(rclone_binary: str, tmp_path: Path) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()
    await rclone.write_file("small.metadata.json", b"{}")
    (tmp_path / "remote" / "big.metadata.json").write_bytes(b"x" * 2_000_000)

    assert await rclone.read_files("*.metadata.json") == {"small.metadata.json": b"{}"}


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        # One file couldn't be read: the others are still returned, but not
        # the one rclone was part way through writing.
        (
            "ERROR : c.metadata.json: object is in archive storage",
            {"a.metadata.json": b"one", "b.metadata.json": b"two"},
        ),
        # Rejected credentials are never papered over.
        ("ERROR : list failed: 401 Unauthorized", None),
    ],
)
async def test_read_files_partial_output(
    tmp_path: Path, stderr: str, expected: dict[str, bytes] | None
) -> None:
    rclone, _ = fake_rclone(
        tmp_path,
        "for dest; do :; done\n"
        'printf one > "$dest/a.metadata.json"\n'
        'printf two > "$dest/b.metadata.json"\n'
        'printf three > "$dest/c.metadata.json.0a1b2c3d.partial"\n'
        f"echo '{stderr}' >&2; exit 1",
    )

    if expected is None:
        with pytest.raises(RcloneError, match="401"):
            await rclone.read_files("*.metadata.json")
    else:
        assert await rclone.read_files("*.metadata.json") == expected


async def test_read_files_folder_is_a_file(rclone_binary: str, tmp_path: Path) -> None:
    # rclone copies a file source whatever the filters, so this must fail
    # rather than list nothing.
    (tmp_path / "remote").write_bytes(b"x" * 2_000_000)
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))

    with pytest.raises(RcloneError, match="is a file, not a folder"):
        await rclone.read_files("*.metadata.json")


async def test_read_files_error_without_output(tmp_path: Path) -> None:
    rclone, _ = fake_rclone(tmp_path, "echo 'ERROR : timeout' >&2; exit 1")

    with pytest.raises(RcloneError, match="timeout"):
        await rclone.read_files("*.metadata.json")


async def test_upload_stream_failing_after_its_last_byte(
    rclone_binary: str, tmp_path: Path
) -> None:
    # rclone could finish the file with what it has, but the stream that
    # produced it failed.
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()
    data = os.urandom(300_000)

    async def fails_at_the_end() -> AsyncIterator[bytes]:
        async for chunk in chunked(data):
            yield chunk
        raise RuntimeError("stream broke")

    with pytest.raises(RuntimeError, match="stream broke"):
        await rclone.upload("backup.tar", fails_at_the_end(), len(data))
    assert incomplete(tmp_path / "remote" / "backup.tar", len(data))


async def test_upload_longer_than_its_size_fails(
    rclone_binary: str, tmp_path: Path
) -> None:
    rclone = make_rclone(rclone_binary, tmp_path, str(tmp_path / "remote"))
    await rclone.mkdir()
    data = os.urandom(300_000)

    with pytest.raises(RcloneError, match="over 299999 bytes"):
        await rclone.upload("backup.tar", chunked(data), len(data) - 1)
    assert incomplete(tmp_path / "remote" / "backup.tar", len(data) - 1)


def incomplete(path: Path, size: int) -> bool:
    """Return True if rclone didn't get all of a file's bytes."""
    # rclone writes in place on the local backend, so a stopped upload can
    # leave a shorter file. Cleaning it up is the backup agent's job.
    return not path.exists() or path.stat().st_size < size


async def test_sftp_host_key_pinned(
    rclone_binary: str, sftp_server: tuple[str, Path], tmp_path: Path
) -> None:
    address, root = sftp_server
    host, port = address.split(":")
    password = await _obscure(rclone_binary, "right")
    rclone = Rclone(
        rclone_binary,
        tmp_path / "pinned.conf",
        "s",
        "Backups",
        host_keys=[server_host_key(root)],
    )
    rclone.write_config(
        f"[s]\ntype = sftp\nhost = {host}\nport = {port}\nuser = u\npass = {password}\n"
    )
    await rclone.mkdir()

    impostor = rclone.with_options([], [other_host_key()])
    with pytest.raises(RcloneError) as excinfo:
        await impostor.list_files()
    assert excinfo.value.host_key_rejected
    assert not excinfo.value.auth_failed

    # Each set of keys has its own file, and they go with the config.
    assert len(list(tmp_path.glob("pinned.*.known_hosts"))) == 2
    rclone.remove_config()
    assert list(tmp_path.glob("pinned*")) == []


async def test_bucket_check_failure_is_raised(tmp_path: Path) -> None:
    rclone, _ = fake_rclone(
        tmp_path, "echo 'api error AccessDenied: Access Denied' >&2; exit 1"
    )

    with pytest.raises(RcloneError) as excinfo:
        await rclone.bucket_exists("bucket")
    assert excinfo.value.returncode == 1

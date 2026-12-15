"""Async wrapper around the rclone command line.

Nothing in here depends on Home Assistant, so it can be tested on its own
against rclone's local backend.
"""

import asyncio
from asyncio.subprocess import DEVNULL, PIPE, Process
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, Sequence
import configparser
import contextlib
from datetime import UTC, datetime
import fnmatch
import functools
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any

from .hostkeys import digest, host_key_algorithms, known_hosts

_LOGGER = logging.getLogger(__name__)

READ_CHUNK_SIZE = 64 * 1024

# How long rclone may go without taking or producing data before it's
# stopped. Generous because some backends buffer whole chunks (96 MiB on B2)
# before reading more, which takes a while on a slow uplink.
DEFAULT_STALL_TIMEOUT = 600

# Short commands (listing, deleting, creating the folder) are waited on as a
# whole. Home Assistant shows no backups until every location has listed
# its own, so an unreachable remote has to fail in about a minute rather
# than retry for ten. rclone's defaults are a 1 minute connect timeout and
# 10 attempts. Extra flags from the options come later and override these.
COMMAND_TIMEOUT = 300
FAIL_FAST_ARGS = ("--contimeout", "20s", "--low-level-retries", "3")

# Metadata files are a few KB. Anything bigger matching the pattern isn't
# ours, and reading it would only use memory.
MAX_METADATA_SIZE = "1M"
# rclone copies a source that's a file, not a folder, whatever the filters
# say. This caps what reading the metadata can fetch if the folder is
# replaced by a large file.
MAX_METADATA_TOTAL = "64M"

# https://rclone.org/docs/#exit-code
EXIT_DIRECTORY_NOT_FOUND = 3
EXIT_FILE_NOT_FOUND = 4


# Strips "2026/12/04 10:00:00 ERROR : " style prefixes from rclone's log lines.
_LOG_PREFIX = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} (?:[A-Z]+ ?: )?")

# rclone can't start with this config or these flags. Running it again
# won't change that.
_CONFIG_INVALID = re.compile(
    r"didn't find backend called|unknown (?:shorthand )?flag", re.IGNORECASE
)

# Messages that mean the remote turned the credentials down, as opposed to
# being unreachable. Each backend words it differently, so this is a list of
# the ones seen in practice. "couldn't fetch token" isn't here: rclone says
# that for any failed token refresh, network errors included.
_AUTH_FAILED = re.compile(
    "|".join(
        [
            r"unauthori[sz]ed",  # HTTP 401: WebDAV, Box and others
            r"invalid_grant|invalid_client|unauthorized_client",  # OAuth refresh
            r"invalid[_ ']+access[_ ']+token",  # Dropbox, pCloud
            r"expired_access_token",  # Dropbox
            r"InvalidAuthenticationToken",  # OneDrive
            r"InvalidAccessKeyId|SignatureDoesNotMatch",  # S3
            # S3, and only for listing: a token that may not delete, say, is
            # short of a permission but still works.
            r"ListObjects(?:V2)?, .*AccessDenied",
            r"invalid api key",  # Filen
            r"unable to authenticate",  # SFTP
            r"log ?in failed|authentication failed|invalid credentials",
        ]
    ),
    re.IGNORECASE,
)


# The SFTP server answered with a host key the location doesn't trust.
_HOST_KEY_REJECTED = re.compile(r"knownhosts: key (?:mismatch|is unknown)")


class RcloneError(Exception):
    """An rclone command failed."""

    def __init__(self, command: str, returncode: int | None, stderr: str) -> None:
        """Keep the exit code and the last line rclone logged."""
        self.command = command
        self.returncode = returncode
        self.reason = last_log_line(stderr) or f"exit code {returncode}"
        self._stderr = stderr
        # Set when another rclone run saved new credentials while this one
        # ran. A rejected token then says nothing about the stored config.
        self.config_changed = False
        # What rclone wrote to stdout before it failed.
        self.output = b""
        super().__init__(f"rclone {command}: {self.reason}")

    @property
    def not_found(self) -> bool:
        """Return True if rclone reported a missing file or directory."""
        return self.returncode in (EXIT_DIRECTORY_NOT_FOUND, EXIT_FILE_NOT_FOUND)

    @property
    def config_invalid(self) -> bool:
        """Return True if rclone refused the config or flags it was given."""
        return _CONFIG_INVALID.search(self._stderr) is not None

    @property
    def credentials_rejected(self) -> bool:
        """Return True if rclone says the remote turned the credentials down."""
        return _AUTH_FAILED.search(self._stderr) is not None

    @property
    def host_key_rejected(self) -> bool:
        """Return True if the SFTP server's host key isn't the one pinned."""
        return _HOST_KEY_REJECTED.search(self._stderr) is not None

    @property
    def auth_failed(self) -> bool:
        """Return True if the stored credentials no longer work."""
        return self.credentials_rejected and not self.config_changed


async def obscure(binary: str, secret: str) -> str:
    """Return a secret in the obscured form rclone config expects.

    The secret goes through stdin, so it never shows up in the process list.
    """
    proc = await asyncio.create_subprocess_exec(
        binary, "obscure", "-", stdin=PIPE, stdout=PIPE, stderr=PIPE
    )
    stdout, stderr = await proc.communicate(secret.encode())
    if proc.returncode:
        raise RcloneError("obscure", proc.returncode, stderr.decode(errors="replace"))
    return stdout.decode().strip()


def last_log_line(stderr: str) -> str:
    """Return the last line rclone logged, without its timestamp and level."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    # A usage error is printed first, followed by the command's help text.
    for line in lines:
        if line.startswith("Error: "):
            return line.removeprefix("Error: ")
    return _LOG_PREFIX.sub("", lines[-1]) if lines else ""


def newer_tokens(stored: str, on_disk: str) -> str:
    """Return on_disk if it differs from stored only by newer OAuth tokens.

    rclone saves a refreshed token straight to its config file. If Home
    Assistant stopped before reading that back, the stored copy is behind,
    and for providers that take each refresh token only once it no longer
    works. Any other difference means the stored config was changed on
    purpose (reauth, reconfigure), so it wins.
    """
    try:
        old, new = _sections(stored), _sections(on_disk)
    except configparser.Error:
        return stored
    if old.keys() != new.keys():
        return stored
    newer = False
    for name, settings in old.items():
        other = new[name]
        if _without_token(settings) != _without_token(other):
            return stored
        if settings.get("token") == other.get("token"):
            continue
        if _token_expiry(other.get("token")) <= _token_expiry(settings.get("token")):
            return stored
        newer = True
    return on_disk if newer else stored


def _sections(text: str) -> dict[str, dict[str, str]]:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(text)
    return {name: dict(parser[name]) for name in parser.sections()}


def _without_token(settings: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in settings.items() if key != "token"}


def _token_expiry(token: str | None) -> datetime:
    """Return when an rclone OAuth token expires, or the earliest time if unknown."""
    try:
        expiry = json.loads(token or "")["expiry"]
        # Go writes nanoseconds; Python 3.11+ reads and truncates them.
        when = datetime.fromisoformat(expiry)
    except LookupError, TypeError, ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class Rclone:
    """Run rclone commands against one folder on one remote."""

    def __init__(
        self,
        binary: str,
        config_file: Path,
        remote: str,
        root: str,
        *,
        cache_dir: Path | None = None,
        on_config_change: Callable[[str], None] | None = None,
        stall_timeout: float = DEFAULT_STALL_TIMEOUT,
        extra_args: Sequence[str] = (),
        host_keys: Sequence[str] = (),
    ) -> None:
        """Set up the wrapper. Call write_config before running anything."""
        self._binary = binary
        self._config_file = config_file
        self._remote = remote
        # "/" is the server's root on SFTP, while "" is the user's home.
        self._root = root.rstrip("/") or root[:1]
        self._cache_dir = cache_dir
        self._on_config_change = on_config_change
        self._stall_timeout = stall_timeout
        self._extra_args = list(extra_args)
        # SFTP host keys to accept. None pinned leaves it to the config.
        self._host_keys = list(host_keys)
        self._known_hosts_file: Path | None = None
        self._config_text: str | None = None
        self._shared = _Shared()
        # Uploads and downloads running now.
        self.active_transfers = 0
        # Backup agent operations running now, from first call to last: an
        # upload includes its metadata and any cleanup after it.
        self.active_operations = 0
        # When and how rclone last failed, for diagnostics. Missing files
        # aren't counted; callers expect those.
        self.last_error: tuple[float, RcloneError] | None = None

    def with_options(
        self, extra_args: Sequence[str], host_keys: Sequence[str]
    ) -> Rclone:
        """Return a wrapper for the same config file with other options.

        It shares this one's lock and config file, so a token it refreshes
        is the one later runs use.
        """
        other = Rclone(
            self._binary,
            self._config_file,
            self._remote,
            self._root,
            cache_dir=self._cache_dir,
            on_config_change=self._on_config_change,
            stall_timeout=self._stall_timeout,
            extra_args=extra_args,
            host_keys=host_keys,
        )
        other._shared = self._shared
        other._config_text = self._config_text
        return other

    def retire(self) -> None:
        """Stop handing on config changes, because the config entry unloaded.

        A transfer started before a reload keeps running on this wrapper, and
        its readback mustn't store a config over one saved since.
        """
        self._shared.retired = True

    @contextlib.contextmanager
    def in_use(self) -> Iterator[None]:
        """Count a backup operation that the location mustn't change under."""
        self.active_operations += 1
        try:
            yield
        finally:
            self.active_operations -= 1

    @property
    def config_text(self) -> str | None:
        """Return the config file as rclone last left it."""
        return self._config_text

    def remote_path(self, name: str = "") -> str:
        """Return the rclone path of the backup folder, or of a file in it."""
        if not name or not self._root:
            return f"{self._remote}:{self._root or name}"
        return f"{self._remote}:{self._root.rstrip('/')}/{name}"

    def write_config(self, text: str) -> None:
        """Write the config file rclone reads. This blocks."""
        self._config_file.parent.mkdir(parents=True, exist_ok=True)
        partial = self._config_file.with_name(self._config_file.name + ".partial")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(partial, self._config_file)
        self._config_text = text

    def restore_config(self, stored: str) -> str:
        """Write the stored config, unless the file already holds newer tokens.

        Returns the config written. This blocks.
        """
        try:
            on_disk = self._config_file.read_text(encoding="utf-8")
        except OSError:
            on_disk = None
        text = stored if on_disk is None else newer_tokens(stored, on_disk)
        self.write_config(text)
        return text

    def remove_config(self) -> None:
        """Delete the config file, which holds the remote's credentials. This blocks."""
        self._config_file.unlink(missing_ok=True)
        for path in self._config_file.parent.glob(
            f"{self._config_file.stem}.*.known_hosts"
        ):
            path.unlink(missing_ok=True)

    async def version(self) -> str:
        """Return the first line of `rclone version`."""
        output = await self._run("version")
        return output.decode(errors="replace").partition("\n")[0].strip()

    async def mkdir(self) -> None:
        """Create the backup folder if it doesn't exist."""
        try:
            await self._run("mkdir", self.remote_path())
        except RcloneError as err:
            if "is a file not a directory" not in err.reason:
                raise
            # rclone also says this when an S3 service refuses the
            # credentials. Listing the folder gives the real reason.
            await self.list_files()
            raise

    async def bucket_exists(self, bucket: str) -> bool:
        """Return False if listing the top of the bucket says it doesn't exist."""
        try:
            await self._run(
                "lsf", "--max-depth", "1", "--dirs-only", f"{self._remote}:{bucket}"
            )
        except RcloneError as err:
            if err.returncode == EXIT_DIRECTORY_NOT_FOUND:
                return False
            raise
        return True

    async def list_files(self) -> list[dict[str, Any]]:
        """List the files in the backup folder as rclone lsjson reports them."""
        try:
            # The server's time saves a request per file on S3, which keeps
            # the upload time in metadata. It's all the sweep needs.
            output = await self._run(
                "lsjson",
                "--files-only",
                "--no-mimetype",
                "--use-server-modtime",
                self.remote_path(),
            )
        except RcloneError as err:
            if err.returncode == EXIT_DIRECTORY_NOT_FOUND:
                return []
            raise
        files: list[dict[str, Any]] = json.loads(output)
        return files

    async def read_files(self, pattern: str) -> dict[str, bytes]:
        """Return the name and contents of each file in the backup folder matching a glob.

        This is a single rclone call however many files match, which matters
        for backends that log in on every run. The files are copied to a
        temporary folder, so each one keeps its name.
        """
        loop = asyncio.get_running_loop()
        folder = Path(
            await loop.run_in_executor(
                None, functools.partial(tempfile.mkdtemp, prefix="rclone_backup_")
            )
        )
        read = functools.partial(_read_folder, folder, pattern)
        try:
            try:
                await self._run(
                    "copy",
                    "--max-depth",
                    "1",
                    "--include",
                    pattern,
                    "--max-size",
                    MAX_METADATA_SIZE,
                    "--max-transfer",
                    MAX_METADATA_TOTAL,
                    # One pass: a file it can't read fails the same way again.
                    "--retries",
                    "1",
                    "--use-server-modtime",
                    self.remote_path(),
                    str(folder),
                )
            except RcloneError as err:
                if err.returncode == EXIT_DIRECTORY_NOT_FOUND:
                    return {}
                files = await loop.run_in_executor(None, read)
                if not files or err.credentials_rejected:
                    raise
                # rclone carries on past a file it can't read (one moved to
                # archive storage, say), so keep the ones it did read.
                _LOGGER.warning("Could not read every %s file: %s", pattern, err.reason)
                return files
            files = await loop.run_in_executor(None, read)
        finally:
            await loop.run_in_executor(
                None, functools.partial(shutil.rmtree, folder, ignore_errors=True)
            )
        if files is None:
            raise self._failed(
                RcloneError(
                    "copy", None, f"{self.remote_path()} is a file, not a folder"
                )
            )
        return files

    async def write_file(self, name: str, data: bytes) -> None:
        """Write a small file to the backup folder."""
        await self._run(
            "rcat", "--size", str(len(data)), self.remote_path(name), stdin=data
        )

    async def delete_file(self, name: str) -> None:
        """Delete a file from the backup folder."""
        await self._run("deletefile", self.remote_path(name))

    async def upload(
        self,
        name: str,
        chunks: AsyncIterator[bytes],
        size: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        """Stream chunks into a file in the backup folder.

        rcat is told the exact size up front. Without it, backends that need
        the length before an upload starts (pCloud, for one) make rclone spool
        the whole file to local disk first.
        """
        self.active_transfers += 1
        try:
            await self._upload(name, chunks, size, on_progress)
        finally:
            self.active_transfers -= 1

    async def _upload(
        self,
        name: str,
        chunks: AsyncIterator[bytes],
        size: int,
        on_progress: Callable[[int], None] | None,
    ) -> None:
        before = self._config_text
        proc = await asyncio.create_subprocess_exec(
            *await self._command("rcat", "--size", str(size), self.remote_path(name)),
            stdin=PIPE,
            stdout=DEVNULL,
            stderr=PIPE,
        )
        assert proc.stdin is not None
        assert proc.stderr is not None
        stdin = proc.stdin
        stderr = asyncio.ensure_future(proc.stderr.read())
        source = aiter(chunks)
        sent = 0

        async def send(chunk: bytes) -> None:
            nonlocal sent
            stdin.write(chunk)
            async with self._progress_within("rcat"):
                await stdin.drain()
            sent += len(chunk)
            if on_progress is not None:
                on_progress(sent)

        try:
            try:
                # rclone can finish the file as soon as it has `size` bytes,
                # so the last chunk waits until the stream has ended cleanly.
                # A stream that fails after its last byte, or has more to give,
                # must not leave a file behind that passes as the backup.
                received = 0
                held: bytes | None = None
                while True:
                    # The backup stream can stall too, and nothing upstream
                    # gives up on it.
                    async with self._progress_within("rcat"):
                        chunk = await anext(source, None)
                    if chunk is None:
                        break
                    received += len(chunk)
                    if received > size:
                        raise self._failed(
                            RcloneError("rcat", None, f"backup is over {size} bytes")
                        )
                    if held is not None:
                        await send(held)
                    held = chunk
                if received != size:
                    raise self._failed(
                        RcloneError(
                            "rcat", None, f"got {received} bytes, expected {size}"
                        )
                    )
                if held is not None:
                    await send(held)
                stdin.close()
                async with self._progress_within("rcat"):
                    await stdin.wait_closed()
            except BrokenPipeError, ConnectionResetError:
                # rclone stopped reading. Its exit status says why.
                pass
            # Backends that upload in chunks still have the last few to send.
            async with self._progress_within("rcat"):
                returncode = await proc.wait()
        except BaseException:
            await _stop(proc)
            stderr.cancel()
            # rclone may have refreshed a token before it was stopped.
            await self._check_config()
            raise

        message = (await stderr).decode(errors="replace")
        await self._check_config()
        if returncode:
            raise self._failed(RcloneError("rcat", returncode, message), before)
        if sent != size:
            raise self._failed(
                RcloneError("rcat", returncode, f"sent {sent} bytes, expected {size}")
            )

    async def download(self, name: str) -> AsyncGenerator[bytes]:
        """Stream a file from the backup folder.

        An error from rclone is raised after the last chunk, so a reader that
        gets to the end without an exception has the whole file.
        """
        self.active_transfers += 1
        try:
            # Closed here, so rclone is stopped as soon as the reader stops.
            async with contextlib.aclosing(self._download(name)) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            self.active_transfers -= 1

    async def _download(self, name: str) -> AsyncGenerator[bytes]:
        before = self._config_text
        proc = await asyncio.create_subprocess_exec(
            *await self._command("cat", self.remote_path(name)),
            stdin=DEVNULL,
            stdout=PIPE,
            stderr=PIPE,
        )
        assert proc.stdout is not None
        assert proc.stderr is not None
        stderr = asyncio.ensure_future(proc.stderr.read())
        try:
            while True:
                # Only waiting on rclone counts, not a slow reader.
                async with self._progress_within("cat"):
                    chunk = await proc.stdout.read(READ_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
            async with self._progress_within("cat"):
                returncode = await proc.wait()
        except BaseException:
            # Includes GeneratorExit when the reader stops early.
            await _stop(proc)
            stderr.cancel()
            await self._check_config()
            raise

        message = (await stderr).decode(errors="replace")
        await self._check_config()
        if returncode:
            raise self._failed(RcloneError("cat", returncode, message), before)

    async def _command(self, *args: str, fail_fast: bool = False) -> list[str]:
        command = [
            self._binary,
            "--config",
            str(self._config_file),
            "--ask-password=false",
            "--log-level",
            "ERROR",
        ]
        if self._cache_dir is not None:
            command += ["--cache-dir", str(self._cache_dir)]
        if self._host_keys:
            command += [
                "--sftp-known-hosts-file",
                str(await self._write_known_hosts()),
                "--sftp-host-key-algorithms",
                host_key_algorithms(self._host_keys),
            ]
        if fail_fast:
            command += FAIL_FAST_ARGS
        # Extra flags go after the subcommand, so a flag that wrongly expects
        # a value can't swallow the subcommand.
        return [*command, args[0], *self._extra_args, *args[1:]]

    async def _write_known_hosts(self) -> Path:
        # Named after what's in it, so a wrapper checking other keys never
        # changes the file a running transfer reads.
        text = known_hosts(self._config_text or "", self._host_keys)
        path = self._config_file.with_name(
            f"{self._config_file.stem}.{digest(text)}.known_hosts"
        )
        if path != self._known_hosts_file:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, _write_file, path, text)
            self._known_hosts_file = path
        return path

    @contextlib.asynccontextmanager
    async def _progress_within(
        self, command: str, limit: float | None = None
    ) -> AsyncIterator[None]:
        """Raise RcloneError if the block takes longer than the stall timeout."""
        seconds = self._stall_timeout if limit is None else limit
        deadline = asyncio.timeout(seconds)
        try:
            async with deadline:
                yield
        except TimeoutError:
            if not deadline.expired():
                raise
            raise self._failed(
                RcloneError(
                    command,
                    None,
                    f"stopped after {seconds:g} seconds without progress",
                )
            ) from None

    def _failed(self, err: RcloneError, before: str | None = None) -> RcloneError:
        if before is not None:
            err.config_changed = self._config_text != before
        if not err.not_found:
            self.last_error = (time.time(), err)
        return err

    async def _run(self, *args: str, stdin: bytes | None = None) -> bytes:
        async with self._shared.run_lock:
            before = self._config_text
            try:
                return await self._run_once(args, stdin, before)
            except RcloneError as err:
                if not (err.config_changed and err.credentials_rejected):
                    raise
            # A transfer refreshed the token while this ran, and the provider
            # turned down the one this run used. Try once more with the new one.
            return await self._run_once(args, stdin, self._config_text)

    async def _run_once(
        self, args: Sequence[str], stdin: bytes | None, before: str | None
    ) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            *await self._command(*args, fail_fast=True),
            stdin=DEVNULL if stdin is None else PIPE,
            stdout=PIPE,
            stderr=PIPE,
        )
        try:
            limit = min(self._stall_timeout, COMMAND_TIMEOUT)
            async with self._progress_within(args[0], limit):
                stdout, stderr = await proc.communicate(stdin)
        except BaseException:
            await _stop(proc)
            await self._check_config()
            raise

        await self._check_config()
        if proc.returncode:
            err = RcloneError(args[0], proc.returncode, stderr.decode(errors="replace"))
            err.output = stdout
            raise self._failed(err, before)
        return stdout

    async def _check_config(self) -> None:
        # rclone rewrites its config file when it refreshes an OAuth token.
        # Hand the new copy on so it can be stored with the config entry.
        loop = asyncio.get_running_loop()
        read = functools.partial(self._config_file.read_text, encoding="utf-8")
        async with self._shared.readback_lock:
            try:
                text = await loop.run_in_executor(None, read)
            except OSError as err:
                _LOGGER.debug("Could not read back %s: %s", self._config_file, err)
                return
            if text == self._config_text:
                return
            self._config_text = text
            if self._on_config_change is not None and not self._shared.retired:
                self._on_config_change(text)


class _Shared:
    """What every wrapper of one config file shares."""

    def __init__(self) -> None:
        # Short commands run one at a time, so two of them never refresh an
        # OAuth token at once: some providers (Box) take each refresh token
        # only once, and the run that loses is turned down.
        self.run_lock = asyncio.Lock()
        # Readbacks run one at a time too. Two that overlapped could finish
        # in the wrong order and leave the older token stored.
        self.readback_lock = asyncio.Lock()
        self.retired = False


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


def _read_folder(folder: Path, pattern: str) -> dict[str, bytes] | None:
    """Return the files copied to a folder that match the pattern.

    Returns None if there's another file, which only happens when the
    source was a file rather than a folder.
    """
    files: dict[str, bytes] = {}
    for path in folder.iterdir():
        if fnmatch.fnmatchcase(path.name, pattern):
            files[path.name] = path.read_bytes()
        # rclone writes to a temporary name first, and removes it on failure.
        elif not path.name.endswith(".partial"):
            return None
    return files


async def _stop(proc: Process) -> None:
    if proc.returncode is not None:
        return
    # It may exit between the returncode check and kill().
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()

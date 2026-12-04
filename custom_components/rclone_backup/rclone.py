"""Async wrapper around the rclone command line.

Nothing in here depends on Home Assistant, so it can be tested on its own
against rclone's local backend.
"""

import asyncio
from asyncio.subprocess import DEVNULL, PIPE, Process
from collections.abc import AsyncIterator, Callable, Sequence
import contextlib
import functools
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

READ_CHUNK_SIZE = 64 * 1024

# How long rclone may go without taking or producing data before it's
# stopped. Generous because some backends buffer whole chunks (96 MiB on B2)
# before reading more, which takes a while on a slow uplink.
DEFAULT_STALL_TIMEOUT = 600

# https://rclone.org/docs/#exit-code
EXIT_DIRECTORY_NOT_FOUND = 3
EXIT_FILE_NOT_FOUND = 4

# ASCII record separator. JSON can't contain it unescaped, so splitting the
# output of `rclone cat` on it is safe.
_SEPARATOR = "\x1e"

# Strips "2026/12/04 10:00:00 ERROR : " style prefixes from rclone's log lines.
_LOG_PREFIX = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} (?:[A-Z]+ ?: )?")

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
            r"invalid api key",  # Filen
            r"unable to authenticate",  # SFTP
            r"log ?in failed|authentication failed|invalid credentials",
        ]
    ),
    re.IGNORECASE,
)


class RcloneError(Exception):
    """An rclone command failed."""

    def __init__(self, command: str, returncode: int | None, stderr: str) -> None:
        """Keep the exit code and the last line rclone logged."""
        self.command = command
        self.returncode = returncode
        self.reason = last_log_line(stderr) or f"exit code {returncode}"
        self._stderr = stderr
        super().__init__(f"rclone {command}: {self.reason}")

    @property
    def not_found(self) -> bool:
        """Return True if rclone reported a missing file or directory."""
        return self.returncode in (EXIT_DIRECTORY_NOT_FOUND, EXIT_FILE_NOT_FOUND)

    @property
    def auth_failed(self) -> bool:
        """Return True if the remote rejected the credentials."""
        return _AUTH_FAILED.search(self._stderr) is not None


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
    ) -> None:
        """Set up the wrapper. Call write_config before running anything."""
        self._binary = binary
        self._config_file = config_file
        self._remote = remote
        self._root = root.rstrip("/")
        self._cache_dir = cache_dir
        self._on_config_change = on_config_change
        self._stall_timeout = stall_timeout
        self._extra_args = list(extra_args)
        self._config_text: str | None = None
        # When and how rclone last failed, for diagnostics. Missing files
        # aren't counted; callers expect those.
        self.last_error: tuple[float, RcloneError] | None = None

    @property
    def config_text(self) -> str | None:
        """Return the config file as rclone last left it."""
        return self._config_text

    def remote_path(self, name: str = "") -> str:
        """Return the rclone path of the backup folder, or of a file in it."""
        path = "/".join(part for part in (self._root, name) if part)
        return f"{self._remote}:{path}"

    def write_config(self, text: str) -> None:
        """Write the config file rclone reads. This blocks."""
        self._config_file.parent.mkdir(parents=True, exist_ok=True)
        partial = self._config_file.with_name(self._config_file.name + ".partial")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(partial, self._config_file)
        self._config_text = text

    def remove_config(self) -> None:
        """Delete the config file, which holds the remote's credentials. This blocks."""
        self._config_file.unlink(missing_ok=True)

    async def version(self) -> str:
        """Return the first line of `rclone version`."""
        output = await self._run("version")
        return output.decode(errors="replace").partition("\n")[0].strip()

    async def mkdir(self) -> None:
        """Create the backup folder if it doesn't exist."""
        await self._run("mkdir", self.remote_path())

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
        return json.loads(output)

    async def read_files(self, pattern: str) -> list[bytes]:
        """Return the contents of each file in the backup folder matching a glob.

        This is a single rclone call however many files match, which matters
        for backends that log in on every run.
        """
        try:
            output = await self._run(
                "cat",
                "--max-depth",
                "1",
                "--include",
                pattern,
                "--separator",
                _SEPARATOR,
                self.remote_path(),
            )
        except RcloneError as err:
            if err.returncode == EXIT_DIRECTORY_NOT_FOUND:
                return []
            raise
        return [part for part in output.split(_SEPARATOR.encode()) if part.strip()]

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
        proc = await asyncio.create_subprocess_exec(
            *self._command("rcat", "--size", str(size), self.remote_path(name)),
            stdin=PIPE,
            stdout=DEVNULL,
            stderr=PIPE,
        )
        assert proc.stdin is not None
        assert proc.stderr is not None
        stderr = asyncio.ensure_future(proc.stderr.read())
        sent = 0
        try:
            try:
                async for chunk in chunks:
                    proc.stdin.write(chunk)
                    async with self._progress_within("rcat"):
                        await proc.stdin.drain()
                    sent += len(chunk)
                    if on_progress is not None:
                        on_progress(sent)
                proc.stdin.close()
                async with self._progress_within("rcat"):
                    await proc.stdin.wait_closed()
            except BrokenPipeError, ConnectionResetError:
                # rclone stopped reading. Its exit status says why.
                pass
            # Backends that upload in chunks still have the last few to send.
            async with self._progress_within("rcat"):
                returncode = await proc.wait()
        except BaseException:
            await _stop(proc)
            stderr.cancel()
            raise

        message = (await stderr).decode(errors="replace")
        await self._check_config()
        if returncode:
            raise self._failed(RcloneError("rcat", returncode, message))
        if sent != size:
            raise self._failed(
                RcloneError("rcat", returncode, f"sent {sent} bytes, expected {size}")
            )

    async def download(self, name: str) -> AsyncIterator[bytes]:
        """Stream a file from the backup folder.

        An error from rclone is raised after the last chunk, so a reader that
        gets to the end without an exception has the whole file.
        """
        proc = await asyncio.create_subprocess_exec(
            *self._command("cat", self.remote_path(name)),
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
            raise

        message = (await stderr).decode(errors="replace")
        await self._check_config()
        if returncode:
            raise self._failed(RcloneError("cat", returncode, message))

    def _command(self, *args: str) -> list[str]:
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
        # Extra flags go after the subcommand, so a flag that wrongly expects
        # a value can't swallow the subcommand.
        return [*command, args[0], *self._extra_args, *args[1:]]

    @contextlib.asynccontextmanager
    async def _progress_within(self, command: str) -> AsyncIterator[None]:
        """Raise RcloneError if the block takes longer than the stall timeout."""
        deadline = asyncio.timeout(self._stall_timeout)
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
                    f"stopped after {self._stall_timeout:g} seconds without progress",
                )
            ) from None

    def _failed(self, err: RcloneError) -> RcloneError:
        if not err.not_found:
            self.last_error = (time.time(), err)
        return err

    async def _run(self, *args: str, stdin: bytes | None = None) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            *self._command(*args),
            stdin=DEVNULL if stdin is None else PIPE,
            stdout=PIPE,
            stderr=PIPE,
        )
        try:
            async with self._progress_within(args[0]):
                stdout, stderr = await proc.communicate(stdin)
        except BaseException:
            await _stop(proc)
            raise

        await self._check_config()
        if proc.returncode:
            raise self._failed(
                RcloneError(args[0], proc.returncode, stderr.decode(errors="replace"))
            )
        return stdout

    async def _check_config(self) -> None:
        # rclone rewrites its config file when it refreshes an OAuth token.
        # Hand the new copy on so it can be stored with the config entry.
        loop = asyncio.get_running_loop()
        read = functools.partial(self._config_file.read_text, encoding="utf-8")
        try:
            text = await loop.run_in_executor(None, read)
        except OSError as err:
            _LOGGER.debug("Could not read back %s: %s", self._config_file, err)
            return
        if text == self._config_text:
            return
        self._config_text = text
        if self._on_config_change is not None:
            self._on_config_change(text)


async def _stop(proc: Process) -> None:
    if proc.returncode is not None:
        return
    # It may exit between the returncode check and kill().
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()

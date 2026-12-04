"""Backup platform for the rclone Backup integration."""

from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import aclosing
from dataclasses import dataclass
from datetime import timedelta
import json
import logging
import re
from time import monotonic
from typing import Any, override

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
    OnProgressCallback,
    suggested_filename,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from . import RcloneConfigEntry
from .const import DATA_BACKUP_AGENT_LISTENERS, DOMAIN
from .rclone import Rclone, RcloneError

_LOGGER = logging.getLogger(__name__)

CACHE_TTL = 300
METADATA_SUFFIX = ".metadata.json"
METADATA_VERSION = 1

# Files left behind by an interrupted upload or delete are removed once they
# are this old. Nothing that young can be swept, so an upload in progress is
# never touched.
ORPHAN_AGE = timedelta(days=1)
SWEEP_INTERVAL = 6 * 3600

# Home Assistant names backups "<name>_<YYYY-MM-DD>_<HH.MM>_<SSffffff>.tar".
# Only metadata and partial files named like that are ever swept. An archive
# without metadata is left alone: it may be a copy put there by hand.
_BASE = r".+_\d{4}-\d{2}-\d{2}_\d{2}\.\d{2}_\d{8}"
_METADATA = re.compile(rf"{_BASE}{re.escape(METADATA_SUFFIX)}")
# rclone's temporary name on backends that upload to a partial file first.
_PARTIAL = re.compile(
    rf"{_BASE}(?:\.tar|{re.escape(METADATA_SUFFIX)})\.[0-9a-f]{{8}}\.partial"
)


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return one backup agent per configured remote."""
    entries: list[RcloneConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    return [RcloneBackupAgent(hass, entry) for entry in entries]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant,
    *,
    listener: Callable[[], None],
    **kwargs: Any,
) -> Callable[[], None]:
    """Register a listener to be called when agents are added or removed."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        hass.data[DATA_BACKUP_AGENT_LISTENERS].remove(listener)
        if not hass.data[DATA_BACKUP_AGENT_LISTENERS]:
            del hass.data[DATA_BACKUP_AGENT_LISTENERS]

    return remove_listener


def backup_filenames(backup: AgentBackup) -> tuple[str, str]:
    """Return the archive and metadata file names for a backup."""
    # Backup names are free text, so keep path separators out of file names.
    base = suggested_filename(backup).removesuffix(".tar")
    base = base.replace("/", "_").replace("\\", "_")
    return f"{base}.tar", f"{base}{METADATA_SUFFIX}"


@dataclass(frozen=True, slots=True)
class StoredBackup:
    """A backup on the remote and the files it's made of."""

    backup: AgentBackup
    archive: str
    metadata: str


def stored_backups(
    files: list[dict[str, Any]], documents: list[bytes]
) -> dict[str, StoredBackup]:
    """Match metadata documents to the archives in the folder.

    A document only counts if it names an archive that has a metadata file
    of the same name next to it and the size the backup should have.
    Anything else (a damaged or hand-edited file) is skipped, so it can't
    point a restore or a delete at another file, or break the list.
    """
    sizes = {file["Name"]: file.get("Size", -1) for file in files}
    found: dict[str, StoredBackup] = {}
    claimed: dict[str, int] = {}
    for raw in documents:
        try:
            document = json.loads(raw)
            archive = document["archive"]
            backup = AgentBackup.from_dict(document["backup"])
            if not isinstance(archive, str) or not isinstance(
                backup.extra_metadata, dict
            ):
                raise TypeError("unexpected value types")
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            _LOGGER.warning("Skipping unreadable backup metadata: %r", err)
            continue
        metadata = archive.removesuffix(".tar") + METADATA_SUFFIX
        if (
            not archive.endswith(".tar")
            or "/" in archive
            or archive not in sizes
            or metadata not in sizes
        ):
            _LOGGER.debug("Skipping %s: no archive and metadata pair", archive)
            continue
        # -1 is a backend that can't tell the size.
        if sizes[archive] not in (backup.size, -1):
            _LOGGER.warning(
                "Skipping %s: it's %s bytes, the backup is %s",
                archive,
                sizes[archive],
                backup.size,
            )
            continue
        claimed[archive] = claimed.get(archive, 0) + 1
        found[backup.backup_id] = StoredBackup(backup, archive, metadata)
    return {
        backup_id: stored
        for backup_id, stored in found.items()
        if claimed[stored.archive] == 1
    }


class RcloneBackupAgent(BackupAgent):
    """Backup agent that stores backups through rclone."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: RcloneConfigEntry) -> None:
        """Set up the agent for one config entry."""
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._rclone: Rclone = entry.runtime_data
        self.name = entry.title
        self.unique_id = entry.entry_id
        self._cache: dict[str, StoredBackup] = {}
        self._cache_expires = 0.0
        # Bumped whenever the folder changes, so a listing that started
        # before the change doesn't get cached.
        self._generation = 0
        self._next_sweep = 0.0

    @override
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: OnProgressCallback,
        **kwargs: Any,
    ) -> None:
        """Upload a backup and its metadata."""
        archive, metadata = backup_filenames(backup)
        document = {
            "version": METADATA_VERSION,
            "archive": archive,
            "backup": backup.as_dict(),
        }
        # A copy already here (the same backup sent again) keeps its archive
        # if this attempt fails. Most backends replace a file only once the
        # new one is complete.
        replacing = await self._has_backup(backup.backup_id)
        try:
            await self._rclone.upload(
                archive,
                await open_stream(),
                backup.size,
                lambda sent: on_progress(bytes_uploaded=sent),
            )
            # The metadata goes up last, so an archive that didn't finish
            # uploading never shows up as a backup.
            await self._rclone.write_file(metadata, json.dumps(document).encode())
        except RcloneError as err:
            if not replacing:
                await self._delete_quietly(archive)
            raise self._agent_error("upload", err) from err
        except Exception:
            # The backup stream itself failed part way through.
            if not replacing:
                await self._delete_quietly(archive)
            raise
        finally:
            self._invalidate()

    async def _has_backup(self, backup_id: str) -> bool:
        try:
            return backup_id in await self._list()
        except BackupAgentError:
            # Can't tell, so assume there's a copy worth keeping.
            return True

    @override
    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        """Download a backup archive."""
        stored = await self._find(backup_id)
        return self._download(stored)

    async def _download(self, stored: StoredBackup) -> AsyncIterator[bytes]:
        received = 0
        try:
            async with aclosing(self._rclone.download(stored.archive)) as chunks:
                async for chunk in chunks:
                    received += len(chunk)
                    yield chunk
        except RcloneError as err:
            raise self._agent_error("download", err) from err
        # rclone only reports what the remote sent. A shortened archive
        # mustn't pass as the whole backup.
        if received != stored.backup.size:
            raise BackupAgentError(
                f"Failed to download backups: {stored.archive} is {received} bytes,"
                f" expected {stored.backup.size}"
            )

    @override
    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        """Delete a backup."""
        stored = await self._find(backup_id)
        try:
            # Archive first. If removing the metadata then fails, the backup
            # stays listed and Home Assistant's retention tries again later,
            # instead of leaving an unlisted archive using space.
            await self._delete_if_present(stored.archive)
            await self._delete_if_present(stored.metadata)
        except RcloneError as err:
            raise self._agent_error("delete", err) from err
        finally:
            self._invalidate()

    @override
    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """List the backups on the remote."""
        return [stored.backup for stored in (await self._list()).values()]

    @override
    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        """Return one backup."""
        return (await self._find(backup_id)).backup

    async def _find(self, backup_id: str) -> StoredBackup:
        if stored := (await self._list()).get(backup_id):
            return stored
        raise BackupNotFound(f"Backup {backup_id} not found")

    async def _list(self) -> dict[str, StoredBackup]:
        if monotonic() < self._cache_expires:
            return self._cache

        generation = self._generation
        try:
            files = await self._rclone.list_files()
            documents = await self._rclone.read_files(f"*{METADATA_SUFFIX}")
        except RcloneError as err:
            raise self._agent_error("list", err) from err

        backups = stored_backups(files, documents)
        if generation == self._generation:
            self._cache = backups
            self._cache_expires = monotonic() + CACHE_TTL

        # Not while an upload runs: it may be about to replace something
        # this listing saw as left over.
        if monotonic() >= self._next_sweep and not self._rclone.active_transfers:
            self._next_sweep = monotonic() + SWEEP_INTERVAL
            await self._sweep(files)
        return backups

    def _invalidate(self) -> None:
        self._generation += 1
        self._cache_expires = 0.0

    async def _sweep(self, files: list[dict[str, Any]]) -> None:
        """Delete old files from uploads or deletes that didn't finish."""
        names = {file["Name"] for file in files}
        cutoff = dt_util.utcnow() - ORPHAN_AGE
        for file in files:
            name = file["Name"]
            if _METADATA.fullmatch(name):
                orphan = name.removesuffix(METADATA_SUFFIX) + ".tar" not in names
            else:
                orphan = _PARTIAL.fullmatch(name) is not None
            if not orphan:
                continue
            modified = dt_util.parse_datetime(file.get("ModTime") or "")
            if modified is None or modified > cutoff:
                continue
            _LOGGER.info("Removing %s, left over from an unfinished upload", name)
            await self._delete_quietly(name)

    def _agent_error(self, action: str, err: RcloneError) -> BackupAgentError:
        if err.auth_failed:
            # Ask for fresh credentials. Does nothing if already asking.
            self._entry.async_start_reauth(self._hass)
        return BackupAgentError(f"Failed to {action} backups: {err.reason}")

    async def _delete_if_present(self, name: str) -> None:
        try:
            await self._rclone.delete_file(name)
        except RcloneError as err:
            if not err.not_found:
                raise

    async def _delete_quietly(self, name: str) -> None:
        try:
            await self._delete_if_present(name)
        except RcloneError as err:
            _LOGGER.warning("Could not remove %s: %s", name, err.reason)

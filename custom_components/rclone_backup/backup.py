"""Backup platform for the rclone Backup integration."""

from collections.abc import AsyncIterator, Callable, Coroutine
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
# Only files named like that are ever swept, so anything else kept in the
# folder is safe.
_BASE = r".+_\d{4}-\d{2}-\d{2}_\d{2}\.\d{2}_\d{8}"
_ARCHIVE = re.compile(rf"{_BASE}\.tar")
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
            await self._delete_quietly(archive)
            raise self._agent_error("upload", err) from err
        except Exception:
            # The backup stream itself failed part way through.
            await self._delete_quietly(archive)
            raise
        finally:
            self._cache_expires = 0.0

    @override
    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        """Download a backup archive."""
        stored = await self._find(backup_id)
        return self._download(stored.archive)

    async def _download(self, archive: str) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._rclone.download(archive):
                yield chunk
        except RcloneError as err:
            raise self._agent_error("download", err) from err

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
            self._cache_expires = 0.0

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

        try:
            files = await self._rclone.list_files()
            documents = await self._rclone.read_files(f"*{METADATA_SUFFIX}")
        except RcloneError as err:
            raise self._agent_error("list", err) from err

        names = {file["Name"] for file in files}
        backups: dict[str, StoredBackup] = {}
        for raw in documents:
            try:
                document = json.loads(raw)
                backup = AgentBackup.from_dict(document["backup"])
                archive = document["archive"]
            except (ValueError, KeyError, TypeError) as err:
                _LOGGER.warning("Skipping unreadable backup metadata: %r", err)
                continue
            if archive not in names:
                _LOGGER.debug("Skipping %s: metadata without an archive", archive)
                continue
            metadata = archive.removesuffix(".tar") + METADATA_SUFFIX
            backups[backup.backup_id] = StoredBackup(backup, archive, metadata)

        self._cache = backups
        self._cache_expires = monotonic() + CACHE_TTL

        if monotonic() >= self._next_sweep:
            self._next_sweep = monotonic() + SWEEP_INTERVAL
            await self._sweep(files)
        return backups

    async def _sweep(self, files: list[dict[str, Any]]) -> None:
        """Delete old files from uploads or deletes that didn't finish."""
        names = {file["Name"] for file in files}
        cutoff = dt_util.utcnow() - ORPHAN_AGE
        for file in files:
            name = file["Name"]
            if _ARCHIVE.fullmatch(name):
                orphan = name.removesuffix(".tar") + METADATA_SUFFIX not in names
            elif _METADATA.fullmatch(name):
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

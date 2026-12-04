"""Tests for the backup agent."""

from collections.abc import AsyncIterator
import json
import os
from pathlib import Path
import time

from homeassistant.components.backup import (
    AddonInfo,
    AgentBackup,
    BackupAgentError,
    BackupNotFound,
    Folder,
)
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.rclone_backup.backup import (
    RcloneBackupAgent,
    async_get_backup_agents,
    async_register_backup_agents_listener,
    backup_filenames,
    stored_backups,
)
from custom_components.rclone_backup.const import (
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    DATA_BACKUP_AGENT_LISTENERS,
    DOMAIN,
)
from custom_components.rclone_backup.rclone import RcloneError

from .conftest import WebDav


def make_backup(size: int, name: str = "Automatic backup 2026.12.0") -> AgentBackup:
    return AgentBackup(
        addons=[AddonInfo(name="Test", slug="test", version="1.0.0")],
        backup_id="abc123",
        date="2026-12-04T05:29:37.007054+00:00",
        database_included=True,
        extra_metadata={"with_automatic_settings": True},
        folders=[Folder.MEDIA],
        homeassistant_included=True,
        homeassistant_version="2026.12.0",
        name=name,
        protected=True,
        size=size,
    )


def stream_of(data: bytes, fail_after: int | None = None):
    async def open_stream() -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            for start in range(0, len(data), 10_000):
                if fail_after is not None and start >= fail_after:
                    raise RuntimeError("stream broke")
                yield data[start : start + 10_000]

        return chunks()

    return open_stream


async def get_agent(hass: HomeAssistant) -> RcloneBackupAgent:
    agents = await async_get_backup_agents(hass)
    assert len(agents) == 1
    assert isinstance(agents[0], RcloneBackupAgent)
    return agents[0]


async def test_backup_filenames() -> None:
    archive, metadata = backup_filenames(make_backup(1))
    assert archive == "Automatic_backup_2026.12.0_2026-12-04_05.29_37007054.tar"
    assert (
        metadata == "Automatic_backup_2026.12.0_2026-12-04_05.29_37007054.metadata.json"
    )


async def test_backup_filenames_strip_separators() -> None:
    archive, _ = backup_filenames(make_backup(1, name="before/after\\upgrade"))
    assert "/" not in archive
    assert "\\" not in archive


@pytest.mark.usefixtures("setup_entry")
async def test_agent_lifecycle(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    data = os.urandom(123_456)
    backup = make_backup(len(data))
    progress: list[int] = []

    await agent.async_upload_backup(
        open_stream=stream_of(data),
        backup=backup,
        on_progress=lambda *, bytes_uploaded, **_: progress.append(bytes_uploaded),
    )

    archive, metadata = backup_filenames(backup)
    assert (remote_dir / archive).read_bytes() == data
    stored = json.loads((remote_dir / metadata).read_text())
    assert stored["archive"] == archive
    assert progress[-1] == len(data)

    assert await agent.async_list_backups() == [backup]
    assert await agent.async_get_backup(backup.backup_id) == backup

    stream = await agent.async_download_backup(backup.backup_id)
    assert b"".join([chunk async for chunk in stream]) == data

    await agent.async_delete_backup(backup.backup_id)
    assert list(remote_dir.iterdir()) == []
    assert await agent.async_list_backups() == []


@pytest.mark.usefixtures("setup_entry")
async def test_unknown_backup(hass: HomeAssistant) -> None:
    agent = await get_agent(hass)

    with pytest.raises(BackupNotFound):
        await agent.async_get_backup("nope")
    with pytest.raises(BackupNotFound):
        await agent.async_download_backup("nope")
    with pytest.raises(BackupNotFound):
        await agent.async_delete_backup("nope")


@pytest.mark.usefixtures("setup_entry")
async def test_upload_size_mismatch(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    data = os.urandom(20_000)

    with pytest.raises(BackupAgentError):
        await agent.async_upload_backup(
            open_stream=stream_of(data),
            backup=make_backup(len(data) + 1),
            on_progress=lambda **_: None,
        )

    assert list(remote_dir.iterdir()) == []
    assert await agent.async_list_backups() == []


@pytest.mark.usefixtures("setup_entry")
async def test_upload_stream_failure(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    data = os.urandom(50_000)

    with pytest.raises(RuntimeError):
        await agent.async_upload_backup(
            open_stream=stream_of(data, fail_after=20_000),
            backup=make_backup(len(data)),
            on_progress=lambda **_: None,
        )

    assert not [path for path in remote_dir.iterdir() if path.suffix != ".partial"]
    assert await agent.async_list_backups() == []


@pytest.mark.usefixtures("setup_entry")
async def test_list_skips_bad_metadata(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    good = make_backup(3)
    archive, metadata = backup_filenames(good)
    (remote_dir / archive).write_bytes(b"abc")
    (remote_dir / metadata).write_text(
        json.dumps({"version": 1, "archive": archive, "backup": good.as_dict()})
    )
    # Unparseable, missing fields, and metadata whose archive is gone.
    (remote_dir / "broken.metadata.json").write_text("{not json")
    (remote_dir / "partial.metadata.json").write_text(json.dumps({"version": 1}))
    orphan = make_backup(3, name="orphan")
    (remote_dir / "orphan.metadata.json").write_text(
        json.dumps(
            {
                "version": 1,
                "archive": "orphan.tar",
                "backup": {**orphan.as_dict(), "backup_id": "o"},
            }
        )
    )

    assert await agent.async_list_backups() == [good]


@pytest.mark.usefixtures("setup_entry")
async def test_delete_when_archive_already_gone(
    hass: HomeAssistant, remote_dir: Path
) -> None:
    agent = await get_agent(hass)
    data = b"payload"
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    await agent.async_list_backups()
    archive, _ = backup_filenames(backup)
    (remote_dir / archive).unlink()

    await agent.async_delete_backup(backup.backup_id)
    assert list(remote_dir.iterdir()) == []


@pytest.mark.usefixtures("setup_entry")
async def test_list_error(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    # A file where the folder should be makes rclone fail to list it.
    remote_dir.rmdir()
    remote_dir.write_text("not a folder")

    with pytest.raises(BackupAgentError):
        await agent.async_list_backups()


async def test_agents_listed(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    config_entry: MockConfigEntry,
) -> None:
    assert await async_setup_component(hass, "backup", {"backup": {}})
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "backup/agents/info"})
    response = await client.receive_json()

    assert response["success"]
    assert {
        "agent_id": f"rclone_backup.{config_entry.entry_id}",
        "name": config_entry.title,
    } in response["result"]["agents"]

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    await client.send_json_auto_id({"type": "backup/agents/info"})
    response = await client.receive_json()
    assert all(
        agent["agent_id"] != f"rclone_backup.{config_entry.entry_id}"
        for agent in response["result"]["agents"]
    )


@pytest.mark.usefixtures("setup_entry")
async def test_sweep_leftovers(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    kept = make_backup(3)
    archive, metadata = backup_filenames(kept)
    (remote_dir / archive).write_bytes(b"abc")
    (remote_dir / metadata).write_text(
        json.dumps({"version": 1, "archive": archive, "backup": kept.as_dict()})
    )
    leftovers = [
        "Delete_2026-12-01_05.29_22222222.metadata.json",
        "Upload_2026-12-01_05.29_33333333.tar.0a1b2c3d.partial",
    ]
    # An archive without metadata may have been copied in by hand.
    others = [
        "notes.tar",
        "photo.jpg",
        "Upload_2026-12-01_05.29_44444444.tar.bak",
        "Upload_2026-12-01_05.29_11111111.tar",
    ]
    for name in leftovers + others:
        (remote_dir / name).write_bytes(b"x")
    two_days_ago = time.time() - 2 * 86400
    for path in remote_dir.iterdir():
        os.utime(path, (two_days_ago, two_days_ago))
    # An upload that's still going: no metadata yet, but recent.
    (remote_dir / "Running_2026-12-04_05.29_55555555.tar").write_bytes(b"x")

    assert await agent.async_list_backups() == [kept]

    assert sorted(path.name for path in remote_dir.iterdir()) == sorted(
        [archive, metadata, *others, "Running_2026-12-04_05.29_55555555.tar"]
    )


async def test_rejected_credentials_during_use_start_reauth(
    hass: HomeAssistant, webdav: WebDav, rclone_binary: str
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_RCLONE_CONFIG: webdav.config("right"),
            CONF_REMOTE: "dav",
            CONF_PATH: "Backups",
            CONF_RCLONE_PATH: rclone_binary,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    agent = await get_agent(hass)
    # Stand in for the password being changed on the server.
    await hass.async_add_executor_job(
        entry.runtime_data.write_config, webdav.config("wrong")
    )

    with pytest.raises(BackupAgentError, match="401"):
        await agent.async_list_backups()
    await hass.async_block_till_done()

    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"


def listing(*names_and_sizes: tuple[str, int]) -> list[dict[str, object]]:
    return [{"Name": name, "Size": size} for name, size in names_and_sizes]


def document(backup: AgentBackup, archive: str, **changes: object) -> bytes:
    return json.dumps(
        {"version": 1, "archive": archive, "backup": {**backup.as_dict(), **changes}}
    ).encode()


async def test_stored_backups_checks_each_document() -> None:
    backup = make_backup(3)
    files = listing(
        ("a.tar", 3),
        ("a.metadata.json", 100),
        ("short.tar", 2),
        ("short.metadata.json", 100),
        ("nometa.tar", 3),
        ("unknown.tar", -1),
        ("unknown.metadata.json", 100),
    )
    documents = [
        document(backup, "a.tar"),
        # Smaller than the backup: a damaged copy.
        document(backup, "short.tar", backup_id="short"),
        # The archive's own metadata file isn't there.
        document(backup, "nometa.tar", backup_id="nometa"),
        # Pointing outside the folder, or at a file that isn't an archive.
        document(backup, "../a.tar", backup_id="up"),
        document(backup, "sub/a.tar", backup_id="sub"),
        document(backup, "a.metadata.json", backup_id="meta"),
        document(backup, "a.tar", backup_id="bad", extra_metadata="x"),
        json.dumps({"version": 1, "archive": 5, "backup": backup.as_dict()}).encode(),
        # A backend that doesn't report sizes.
        document(backup, "unknown.tar", backup_id="unknown"),
    ]

    found = stored_backups(files, documents)

    assert sorted(found) == ["abc123", "unknown"]
    assert found["abc123"].archive == "a.tar"
    assert found["abc123"].metadata == "a.metadata.json"


async def test_stored_backups_drops_shared_archive() -> None:
    # Two backups naming one archive: deleting either would remove the other's.
    backup = make_backup(3)
    files = listing(("a.tar", 3), ("a.metadata.json", 100))
    documents = [document(backup, "a.tar"), document(backup, "a.tar", backup_id="x")]

    assert stored_backups(files, documents) == {}


@pytest.mark.usefixtures("setup_entry")
async def test_failed_reupload_keeps_the_copy(
    hass: HomeAssistant, remote_dir: Path
) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )

    with pytest.raises(RuntimeError):
        await agent.async_upload_backup(
            open_stream=stream_of(data, fail_after=20_000),
            backup=backup,
            on_progress=lambda **_: None,
        )

    assert await agent.async_list_backups() == [backup]
    archive, _ = backup_filenames(backup)
    assert (remote_dir / archive).read_bytes() == data


@pytest.mark.usefixtures("setup_entry")
async def test_short_download_fails(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    await agent.async_list_backups()
    # Cut short after it was listed.
    archive, _ = backup_filenames(backup)
    (remote_dir / archive).write_bytes(data[:1000])

    stream = await agent.async_download_backup(backup.backup_id)
    with pytest.raises(BackupAgentError, match="1000 bytes, expected 50000"):
        async for _ in stream:
            pass


@pytest.mark.usefixtures("setup_entry")
async def test_no_sweep_during_transfer(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    remote_dir.mkdir(exist_ok=True)
    leftover = remote_dir / "Delete_2026-12-01_05.29_22222222.metadata.json"
    leftover.write_text("{}")
    two_days_ago = time.time() - 2 * 86400
    os.utime(leftover, (two_days_ago, two_days_ago))
    rclone = agent._rclone

    rclone.active_transfers = 1
    await agent.async_list_backups()
    assert leftover.exists()

    rclone.active_transfers = 0
    agent._invalidate()
    await agent.async_list_backups()
    assert not leftover.exists()


@pytest.mark.usefixtures("setup_entry")
async def test_listing_overtaken_by_a_change_is_not_cached(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await get_agent(hass)
    rclone = agent._rclone
    list_files = rclone.list_files

    async def list_then_change() -> list[dict[str, object]]:
        files = await list_files()
        # An upload finishes while this listing is still reading metadata.
        agent._invalidate()
        return files

    monkeypatch.setattr(rclone, "list_files", list_then_change)
    await agent.async_list_backups()
    assert agent._cache_expires == 0.0


@pytest.mark.usefixtures("setup_entry")
async def test_download_closed_early(hass: HomeAssistant) -> None:
    agent = await get_agent(hass)
    data = os.urandom(1_000_000)
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )

    stream = await agent.async_download_backup(backup.backup_id)
    assert await anext(stream)
    await stream.aclose()

    assert agent._rclone.active_transfers == 0


async def test_agents_listener_removed(hass: HomeAssistant) -> None:
    def listener() -> None:
        pass

    remove = async_register_backup_agents_listener(hass, listener=listener)
    assert hass.data[DATA_BACKUP_AGENT_LISTENERS] == [listener]

    remove()
    assert DATA_BACKUP_AGENT_LISTENERS not in hass.data


def rclone_fails(command: str, message: str):
    async def fail(*args: object, **kwargs: object) -> None:
        raise RcloneError(command, 1, message)

    return fail


@pytest.mark.usefixtures("setup_entry")
async def test_upload_error_when_listing_fails(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The folder can't be listed, so a copy may be there: nothing is deleted.
    agent = await get_agent(hass)
    rclone = agent._rclone
    deleted: list[str] = []

    async def delete_file(name: str) -> None:
        deleted.append(name)

    monkeypatch.setattr(rclone, "list_files", rclone_fails("lsjson", "list failed"))
    monkeypatch.setattr(rclone, "upload", rclone_fails("rcat", "upload failed"))
    monkeypatch.setattr(rclone, "delete_file", delete_file)

    with pytest.raises(
        BackupAgentError, match="Failed to upload backups: upload failed"
    ):
        await agent.async_upload_backup(
            open_stream=stream_of(b"abc"),
            backup=make_backup(3),
            on_progress=lambda **_: None,
        )
    assert deleted == []


@pytest.mark.usefixtures("setup_entry")
async def test_failed_upload_cleanup_fails(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = await get_agent(hass)
    monkeypatch.setattr(
        agent._rclone, "delete_file", rclone_fails("deletefile", "permission denied")
    )

    with pytest.raises(RuntimeError):
        await agent.async_upload_backup(
            open_stream=stream_of(b"x" * 50_000, fail_after=20_000),
            backup=make_backup(50_000),
            on_progress=lambda **_: None,
        )
    assert "permission denied" in caplog.text


@pytest.mark.usefixtures("setup_entry")
async def test_download_error(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    data = b"payload"
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    await agent.async_list_backups()
    archive, _ = backup_filenames(backup)
    (remote_dir / archive).unlink()

    stream = await agent.async_download_backup(backup.backup_id)
    with pytest.raises(BackupAgentError, match="Failed to download backups"):
        async for _ in stream:
            pass


@pytest.mark.usefixtures("setup_entry")
async def test_delete_error(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await get_agent(hass)
    data = b"payload"
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    monkeypatch.setattr(
        agent._rclone, "delete_file", rclone_fails("deletefile", "permission denied")
    )

    with pytest.raises(BackupAgentError, match="Failed to delete backups"):
        await agent.async_delete_backup(backup.backup_id)

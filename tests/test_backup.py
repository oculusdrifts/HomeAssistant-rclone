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
    backup_filenames,
)
from custom_components.rclone_backup.const import (
    CONF_PATH,
    CONF_RCLONE_CONFIG,
    CONF_RCLONE_PATH,
    CONF_REMOTE,
    DOMAIN,
)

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
        "Upload_2026-12-01_05.29_11111111.tar",
        "Delete_2026-12-01_05.29_22222222.metadata.json",
        "Upload_2026-12-01_05.29_33333333.tar.0a1b2c3d.partial",
    ]
    others = ["notes.tar", "photo.jpg", "Upload_2026-12-01_05.29_44444444.tar.bak"]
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

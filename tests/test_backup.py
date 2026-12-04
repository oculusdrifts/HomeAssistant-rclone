"""Tests for the backup agent."""

from collections.abc import AsyncIterator
import json
import os
from pathlib import Path
import re
import time

from homeassistant.components.backup import (
    AddonInfo,
    AgentBackup,
    BackupAgentError,
    BackupNotFound,
    Folder,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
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

from .conftest import WebDav, _obscure


def make_backup(
    size: int, name: str = "Automatic backup 2026.12.0", *, protected: bool = True
) -> AgentBackup:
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
        protected=protected,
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
        # From a copy uploaded while the usual name was taken.
        "Delete_2026-12-01_05.29_22222222.4e5f6a7b.metadata.json",
        "Upload_2026-12-01_05.29_33333333.4e5f6a7b.tar.0a1b2c3d.partial",
    ]
    # An archive without metadata may have been copied in by hand.
    others = [
        "notes.tar",
        "photo.jpg",
        "Upload_2026-12-01_05.29_44444444.tar.bak",
        "Upload_2026-12-01_05.29_11111111.tar",
        "Upload_2026-12-01_05.29_11111111.4e5f6a7b.tar",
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


@pytest.mark.usefixtures("setup_entry")
async def test_rejected_host_key_during_use_opens_an_issue(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await get_agent(hass)
    message = "CRITICAL: NewFs: ssh: handshake failed: knownhosts: key mismatch"
    monkeypatch.setattr(agent._rclone, "list_files", rclone_fails("lsjson", message))

    with pytest.raises(BackupAgentError, match="key mismatch"):
        await agent.async_list_backups()

    # Not a login problem: no reauth, an issue pointing at Configure.
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"setup_failed_{agent.unique_id}"
    )
    assert issue is not None
    assert issue.translation_key == "host_key_rejected"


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
        ("up.metadata.json", 100),
        ("sub.metadata.json", 100),
        ("meta.metadata.json", 100),
        ("bad.tar", 3),
        ("bad.metadata.json", 100),
        ("five.metadata.json", 100),
        ("unknown.tar", -1),
        ("unknown.metadata.json", 100),
    )
    documents = {
        "a.metadata.json": document(backup, "a.tar"),
        # Smaller than the backup: a damaged copy.
        "short.metadata.json": document(backup, "short.tar", backup_id="short"),
        # Written after the listing, so it isn't in it.
        "nometa.metadata.json": document(backup, "nometa.tar", backup_id="nometa"),
        # Naming an archive other than its own: outside the folder, in a
        # subfolder, or a file that isn't an archive.
        "up.metadata.json": document(backup, "../a.tar", backup_id="up"),
        "sub.metadata.json": document(backup, "sub/a.tar", backup_id="sub"),
        "meta.metadata.json": document(backup, "a.metadata.json", backup_id="meta"),
        "bad.metadata.json": document(
            backup, "bad.tar", backup_id="bad", extra_metadata="x"
        ),
        "five.metadata.json": json.dumps(
            {"version": 1, "archive": 5, "backup": backup.as_dict()}
        ).encode(),
        "other.txt": document(backup, "a.tar", backup_id="txt"),
        # A backend that doesn't report sizes.
        "unknown.metadata.json": document(backup, "unknown.tar", backup_id="unknown"),
    }

    found = stored_backups(files, documents)

    assert sorted(found) == ["abc123", "unknown"]
    assert found["abc123"].archive == "a.tar"
    assert found["abc123"].metadata == "a.metadata.json"


async def test_stored_backups_ignores_metadata_naming_another_archive() -> None:
    # A metadata file copied in from elsewhere names an archive that has its
    # own: it mustn't list that archive twice, or hide the real backup.
    backup = make_backup(3)
    files = listing(("a.tar", 3), ("a.metadata.json", 100), ("b.metadata.json", 100))
    documents = {
        "a.metadata.json": document(backup, "a.tar"),
        "b.metadata.json": document(backup, "a.tar", backup_id="x"),
    }

    found = stored_backups(files, documents)

    assert list(found) == ["abc123"]
    assert found["abc123"].others == ()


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
            backup=make_backup(len(data), protected=False),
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
    assert agent._rclone.active_operations == 0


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
    # The folder can't be listed, so a copy may be there. The upload goes to a
    # name nothing else has, and only that is cleaned up.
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
    archive, _ = backup_filenames(make_backup(3))
    base = re.escape(archive.removesuffix(".tar"))
    assert len(deleted) == 1
    assert re.fullmatch(rf"{base}\.[0-9a-f]{{8}}\.tar", deleted[0])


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


async def setup_sftp_entry(
    hass: HomeAssistant, sftp_server: tuple[str, Path], rclone_binary: str
) -> RcloneBackupAgent:
    address, _ = sftp_server
    host, port = address.split(":")
    password = await _obscure(rclone_binary, "right")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="sftp:Backups",
        data={
            CONF_RCLONE_CONFIG: (
                f"[sftp]\ntype = sftp\nhost = {host}\nport = {port}\n"
                f"user = u\npass = {password}\n"
            ),
            CONF_REMOTE: "sftp",
            CONF_PATH: "Backups",
            CONF_RCLONE_PATH: rclone_binary,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return await get_agent(hass)


async def test_failed_reupload_keeps_the_copy_on_sftp(
    hass: HomeAssistant, sftp_server: tuple[str, Path], rclone_binary: str
) -> None:
    # SFTP writes over a file in place, so the good copy's name must not be
    # where a second attempt goes.
    agent = await setup_sftp_entry(hass, sftp_server, rclone_binary)
    # Over rclone's 100 KiB streaming cutoff, so it writes as it reads.
    data = os.urandom(300_000)
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )

    # The same backup again, unencrypted this time, so it isn't a copy of
    # what's there.
    with pytest.raises(RuntimeError):
        await agent.async_upload_backup(
            open_stream=stream_of(data, fail_after=200_000),
            backup=make_backup(len(data), protected=False),
            on_progress=lambda **_: None,
        )

    assert await agent.async_list_backups() == [backup]
    archive, metadata = backup_filenames(backup)
    folder = sftp_server[1] / "Backups"
    assert (folder / archive).read_bytes() == data
    assert sorted(path.name for path in folder.iterdir()) == sorted([archive, metadata])


async def test_reupload_replaces_the_copy_on_sftp(
    hass: HomeAssistant, sftp_server: tuple[str, Path], rclone_binary: str
) -> None:
    agent = await setup_sftp_entry(hass, sftp_server, rclone_binary)
    data = os.urandom(300_000)
    await agent.async_upload_backup(
        open_stream=stream_of(data),
        backup=make_backup(len(data)),
        on_progress=lambda **_: None,
    )

    again = make_backup(len(data), protected=False)
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=again, on_progress=lambda **_: None
    )

    assert await agent.async_list_backups() == [again]
    archive, _ = backup_filenames(again)
    base = re.escape(archive.removesuffix(".tar"))
    names = sorted(path.name for path in (sftp_server[1] / "Backups").iterdir())
    assert len(names) == 2
    for name in names:
        assert re.fullmatch(rf"{base}\.[0-9a-f]{{8}}\.(?:tar|metadata\.json)", name)
    stream = await agent.async_download_backup(again.backup_id)
    assert b"".join([chunk async for chunk in stream]) == data


@pytest.mark.usefixtures("setup_entry")
async def test_same_backup_again_is_kept(hass: HomeAssistant, remote_dir: Path) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    before = sorted(path.name for path in remote_dir.iterdir())

    async def not_opened() -> AsyncIterator[bytes]:
        raise AssertionError("the backup was read again")

    await agent.async_upload_backup(
        open_stream=not_opened, backup=backup, on_progress=lambda **_: None
    )

    assert sorted(path.name for path in remote_dir.iterdir()) == before
    assert await agent.async_list_backups() == [backup]


@pytest.mark.usefixtures("setup_entry")
async def test_upload_leaves_a_file_with_its_name_alone(
    hass: HomeAssistant, remote_dir: Path
) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    backup = make_backup(len(data))
    archive, _ = backup_filenames(backup)
    remote_dir.mkdir(exist_ok=True)
    (remote_dir / archive).write_bytes(b"put here by hand")

    with pytest.raises(RuntimeError):
        await agent.async_upload_backup(
            open_stream=stream_of(data, fail_after=20_000),
            backup=backup,
            on_progress=lambda **_: None,
        )
    assert (remote_dir / archive).read_bytes() == b"put here by hand"

    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    assert await agent.async_list_backups() == [backup]
    assert (remote_dir / archive).read_bytes() == b"put here by hand"


@pytest.mark.usefixtures("setup_entry")
async def test_copied_metadata_file_is_ignored(
    hass: HomeAssistant, remote_dir: Path
) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    _, metadata = backup_filenames(backup)
    # As if copied in from another folder, naming this folder's archive.
    stray = "Other_2026-12-01_05.00_00000000.metadata.json"
    (remote_dir / stray).write_bytes((remote_dir / metadata).read_bytes())
    agent._invalidate()

    assert await agent.async_list_backups() == [backup]

    await agent.async_delete_backup(backup.backup_id)
    assert sorted(path.name for path in remote_dir.iterdir()) == [stray]


async def test_stored_backups_prefers_the_newest_copy() -> None:
    # A replaced copy whose files couldn't be deleted: both are complete.
    backup = make_backup(3)
    files = [
        {"Name": "a.tar", "Size": 3, "ModTime": "2026-12-01T05:00:00Z"},
        {"Name": "a.metadata.json", "Size": 100, "ModTime": "2026-12-01T05:00:00Z"},
        {"Name": "a.0a1b2c3d.tar", "Size": 3, "ModTime": "2026-12-02T05:00:00Z"},
        {
            "Name": "a.0a1b2c3d.metadata.json",
            "Size": 100,
            "ModTime": "2026-12-02T05:00:00Z",
        },
    ]
    documents = {
        "a.0a1b2c3d.metadata.json": document(backup, "a.0a1b2c3d.tar"),
        "a.metadata.json": document(backup, "a.tar"),
    }

    found = stored_backups(files, documents)

    assert found["abc123"].archive == "a.0a1b2c3d.tar"
    assert found["abc123"].others == ("a.tar", "a.metadata.json")
    assert stored_backups(files, dict(reversed(documents.items()))) == found


@pytest.mark.usefixtures("setup_entry")
async def test_delete_removes_every_copy(
    hass: HomeAssistant, remote_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    await agent.async_upload_backup(
        open_stream=stream_of(data),
        backup=make_backup(len(data)),
        on_progress=lambda **_: None,
    )
    yesterday = time.time() - 86400
    for path in remote_dir.iterdir():
        os.utime(path, (yesterday, yesterday))

    # Replaced, but the old copy can't be deleted.
    monkeypatch.setattr(
        agent._rclone, "delete_file", rclone_fails("deletefile", "permission denied")
    )
    again = make_backup(len(data), protected=False)
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=again, on_progress=lambda **_: None
    )
    monkeypatch.undo()
    assert len(list(remote_dir.iterdir())) == 4
    assert await agent.async_list_backups() == [again]

    await agent.async_delete_backup(again.backup_id)

    assert list(remote_dir.iterdir()) == []
    assert await agent.async_list_backups() == []


@pytest.mark.usefixtures("setup_entry")
async def test_location_busy_for_the_whole_operation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await get_agent(hass)
    rclone = agent._rclone
    seen: list[tuple[str, int, int]] = []
    write_file, delete_file = rclone.write_file, rclone.delete_file

    async def watch_write(name: str, data: bytes) -> None:
        seen.append(("metadata", rclone.active_operations, rclone.active_transfers))
        await write_file(name, data)

    async def watch_delete(name: str) -> None:
        seen.append(("delete", rclone.active_operations, rclone.active_transfers))
        await delete_file(name)

    monkeypatch.setattr(rclone, "write_file", watch_write)
    monkeypatch.setattr(rclone, "delete_file", watch_delete)
    data = b"x" * 50_000
    backup = make_backup(len(data))

    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    stream = await agent.async_download_backup(backup.backup_id)
    assert await anext(stream)
    seen.append(("download", rclone.active_operations, rclone.active_transfers))
    await stream.aclose()
    await agent.async_delete_backup(backup.backup_id)

    assert seen == [
        ("metadata", 1, 0),
        ("download", 1, 1),
        ("delete", 1, 0),
        ("delete", 1, 0),
    ]
    assert rclone.active_operations == 0


@pytest.mark.usefixtures("setup_entry")
async def test_metadata_failure_removes_the_attempt(
    hass: HomeAssistant, remote_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await get_agent(hass)
    data = b"x" * 50_000
    backup = make_backup(len(data))
    await agent.async_upload_backup(
        open_stream=stream_of(data), backup=backup, on_progress=lambda **_: None
    )
    before = sorted(path.name for path in remote_dir.iterdir())
    monkeypatch.setattr(agent._rclone, "write_file", rclone_fails("rcat", "disk full"))

    with pytest.raises(BackupAgentError, match="disk full"):
        await agent.async_upload_backup(
            open_stream=stream_of(data),
            backup=make_backup(len(data), protected=False),
            on_progress=lambda **_: None,
        )

    assert sorted(path.name for path in remote_dir.iterdir()) == before
    assert await agent.async_list_backups() == [backup]

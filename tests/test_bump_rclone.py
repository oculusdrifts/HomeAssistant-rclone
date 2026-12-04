"""Tests for the script that moves the rclone pin."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import shutil

import pytest

from custom_components.rclone_backup.binary import RCLONE_SHA256, RCLONE_VERSION
from scripts import bump_rclone

NEW_VERSION = "99.0.0"

SIGNATURE = """\
-----BEGIN PGP SIGNATURE-----

iF0EARECAB0WIQT79zfs6firGGBL0qyTk14C/ztU+gUCau35RAAKCRCTk14C/ztU
=dvhP
-----END PGP SIGNATURE-----
"""


@dataclass
class Repo:
    binary: Path
    sums: Path

    def bump(self, version: str, sums: str) -> int:
        self.sums.write_text(sums)
        return bump_rclone.main([version, str(self.sums), "--binary", str(self.binary)])


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    """Copy the real binary.py so the patterns are checked against it."""
    binary = tmp_path / "binary.py"
    shutil.copy(bump_rclone.BINARY, binary)
    return Repo(binary, tmp_path / "SHA256SUMS")


def digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def sums_file(version: str, arches: tuple[str, ...] = bump_rclone.ARCHES) -> str:
    names = [bump_rclone.zip_name(version, arch) for arch in arches]
    names += [f"rclone-v{version}-windows-amd64.zip", f"rclone-v{version}.tar.gz"]
    return "".join(f"{digest(name)}  {name}\n" for name in names)


def pinned(version: str, hashes: dict[str, str]) -> str:
    """Return the expected binary.py after a bump."""
    binary = bump_rclone.BINARY.read_text().replace(
        f'RCLONE_VERSION = "{RCLONE_VERSION}"', f'RCLONE_VERSION = "{version}"'
    )
    for arch, old in RCLONE_SHA256.items():
        binary = binary.replace(f'"{arch}": "{old}"', f'"{arch}": "{hashes[arch]}"')
    return binary


def new_hashes(version: str) -> dict[str, str]:
    return {
        arch: digest(bump_rclone.zip_name(version, arch)) for arch in bump_rclone.ARCHES
    }


def assert_unchanged(repo: Repo) -> None:
    assert repo.binary.read_text() == bump_rclone.BINARY.read_text()


async def test_bump(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    assert repo.bump(NEW_VERSION, sums_file(NEW_VERSION)) == 0

    assert repo.binary.read_text() == pinned(NEW_VERSION, new_hashes(NEW_VERSION))
    assert capsys.readouterr().out == f"Pinned rclone {NEW_VERSION}\n"


async def test_version_with_v_prefix(repo: Repo) -> None:
    assert repo.bump(f"v{NEW_VERSION}", sums_file(NEW_VERSION)) == 0

    assert repo.binary.read_text() == pinned(NEW_VERSION, new_hashes(NEW_VERSION))


async def test_already_current(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    # The hashes differ from the pinned ones, so any write would show.
    assert repo.bump(RCLONE_VERSION, sums_file(RCLONE_VERSION)) == 0

    assert_unchanged(repo)
    assert capsys.readouterr().out == f"rclone {RCLONE_VERSION} already pinned\n"


async def test_missing_arch(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    sums = sums_file(NEW_VERSION, arches=("amd64", "arm64"))

    assert repo.bump(NEW_VERSION, sums) == 1

    assert_unchanged(repo)
    assert bump_rclone.zip_name(NEW_VERSION, "arm-v7") in capsys.readouterr().err


async def test_conflicting_hashes(repo: Repo) -> None:
    name = bump_rclone.zip_name(NEW_VERSION, "amd64")
    sums = sums_file(NEW_VERSION) + f"{digest('other')}  {name}\n"

    assert repo.bump(NEW_VERSION, sums) == 1
    assert_unchanged(repo)


async def test_clear_signed(repo: Repo) -> None:
    name = bump_rclone.zip_name(NEW_VERSION, "amd64")
    sums = (
        f"{digest('unsigned')}  {name}\n"
        "-----BEGIN PGP SIGNED MESSAGE-----\n"
        "Hash: SHA1\n"
        "\n"
        f"{sums_file(NEW_VERSION)}"
        f"{SIGNATURE}"
    )

    assert repo.bump(NEW_VERSION, sums) == 0

    # Only the signed lines count.
    assert repo.binary.read_text() == pinned(NEW_VERSION, new_hashes(NEW_VERSION))


async def test_clear_signed_without_signature(repo: Repo) -> None:
    sums = "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA1\n\n" + sums_file(NEW_VERSION)

    assert repo.bump(NEW_VERSION, sums) == 1
    assert_unchanged(repo)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # RCLONE_VERSION twice.
        ("RCLONE_VERSION = ", 'RCLONE_VERSION = "0.0.0"\nRCLONE_VERSION = '),
        # No arm-v7 hash.
        ('"arm-v7": ', '"armv7": '),
    ],
)
async def test_unexpected_layout(
    repo: Repo, capsys: pytest.CaptureFixture[str], old: str, new: str
) -> None:
    text = repo.binary.read_text()
    assert text.count(old) == 1
    repo.binary.write_text(text.replace(old, new))
    edited = repo.binary.read_text()

    assert repo.bump(NEW_VERSION, sums_file(NEW_VERSION)) == 1

    assert repo.binary.read_text() == edited
    assert str(repo.binary) in capsys.readouterr().err


@pytest.mark.parametrize("version", ["1.77", "1.77.0-beta", "latest"])
async def test_bad_version(repo: Repo, version: str) -> None:
    assert repo.bump(version, sums_file(version)) == 1
    assert_unchanged(repo)


@pytest.mark.parametrize("arch", bump_rclone.ARCHES)
async def test_show(repo: Repo, capsys: pytest.CaptureFixture[str], arch: str) -> None:
    assert bump_rclone.main(["--show", arch, "--binary", str(repo.binary)]) == 0

    assert capsys.readouterr().out == f"{RCLONE_VERSION} {RCLONE_SHA256[arch]}\n"


async def test_show_after_bump(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.bump(NEW_VERSION, sums_file(NEW_VERSION))
    capsys.readouterr()

    assert bump_rclone.main(["--show", "amd64", "--binary", str(repo.binary)]) == 0

    expected = digest(bump_rclone.zip_name(NEW_VERSION, "amd64"))
    assert capsys.readouterr().out == f"{NEW_VERSION} {expected}\n"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        [NEW_VERSION],
        ["--show", "x86_64"],
        ["--show", "amd64", NEW_VERSION],
    ],
)
async def test_bad_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        bump_rclone.main(argv)
    assert excinfo.value.code == 2

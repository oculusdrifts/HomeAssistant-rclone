"""Move the pinned rclone release to a new version, or print the pin.

Rewrites RCLONE_VERSION and RCLONE_SHA256 in binary.py from the release's
SHA256SUMS file. Check the signature on SHA256SUMS before running this; the
file can be passed as published (clear-signed) or as the text extracted from it.

    python scripts/bump_rclone.py 1.77.0 SHA256SUMS

The workflows install the pinned rclone using what --show prints, so binary.py
is the only file a bump changes:

    python scripts/bump_rclone.py --show amd64
    1.76.0 b00f00b3...
"""

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
BINARY = ROOT / "custom_components" / "rclone_backup" / "binary.py"

ARCHES = ("amd64", "arm64", "arm-v7")

VERSION = re.compile(r"\d+\.\d+\.\d+")
SUM_LINE = re.compile(r"(?P<digest>[0-9a-fA-F]{64}) [ *](?P<name>\S+)")
SIGNED_HEADER = "-----BEGIN PGP SIGNED MESSAGE-----"
SIGNATURE_HEADER = "-----BEGIN PGP SIGNATURE-----"

BINARY_VERSION = re.compile(r'^RCLONE_VERSION = "(?P<value>[^"\n]*)"$', re.M)


def binary_hash(arch: str) -> re.Pattern[str]:
    """Match the RCLONE_SHA256 entry for arch."""
    return re.compile(rf'^ +"{re.escape(arch)}": "(?P<value>[0-9a-f]{{64}})",$', re.M)


class BumpError(Exception):
    """The pin can't be moved."""


def zip_name(version: str, arch: str) -> str:
    """Return the name of the release file for arch."""
    return f"rclone-v{version}-linux-{arch}.zip"


def signed_text(text: str) -> str:
    """Return the signed part of a clear-signed message, or text if unsigned."""
    lines = [line.rstrip() for line in text.splitlines()]
    if SIGNED_HEADER not in lines:
        return text
    start = lines.index(SIGNED_HEADER)
    try:
        # Armor headers such as "Hash: SHA1" end at the first blank line.
        body = lines.index("", start) + 1
        end = lines.index(SIGNATURE_HEADER, body)
    except ValueError:
        raise BumpError("SHA256SUMS is not a complete clear-signed message") from None
    return "\n".join(lines[body:end])


def release_hashes(sums: str, version: str) -> dict[str, str]:
    """Return the SHA-256 of each architecture's zip, read from SHA256SUMS."""
    digests: dict[str, str] = {}
    for line in signed_text(sums).splitlines():
        if (match := SUM_LINE.fullmatch(line.strip())) is None:
            continue
        name, digest = match["name"], match["digest"].lower()
        if digests.setdefault(name, digest) != digest:
            raise BumpError(f"SHA256SUMS lists {name} with two different hashes")

    names = {arch: zip_name(version, arch) for arch in ARCHES}
    if missing := [name for name in names.values() if name not in digests]:
        raise BumpError(f"SHA256SUMS has no entry for {', '.join(missing)}")
    return {arch: digests[name] for arch, name in names.items()}


def find_one(pattern: re.Pattern[str], text: str, path: Path) -> re.Match[str]:
    """Return the only match of pattern, failing if there are none or several."""
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise BumpError(
            f"{path}: expected one line matching {pattern.pattern!r}, "
            f"found {len(matches)}"
        )
    return matches[0]


def replace_one(pattern: re.Pattern[str], value: str, text: str, path: Path) -> str:
    """Replace the value group of the only match of pattern."""
    start, end = find_one(pattern, text, path).span("value")
    return text[:start] + value + text[end:]


def pinned(binary_path: Path, arch: str) -> tuple[str, str]:
    """Return the pinned version and the SHA-256 of arch's zip."""
    binary = binary_path.read_text(encoding="utf-8")
    return (
        find_one(BINARY_VERSION, binary, binary_path)["value"],
        find_one(binary_hash(arch), binary, binary_path)["value"],
    )


def bump(version: str, sums_path: Path, binary_path: Path) -> bool:
    """Pin version in binary.py. Return False if it's already pinned."""
    if VERSION.fullmatch(version) is None:
        raise BumpError(f"{version!r} is not a release version such as 1.77.0")

    binary = binary_path.read_text(encoding="utf-8")
    if find_one(BINARY_VERSION, binary, binary_path)["value"] == version:
        return False

    hashes = release_hashes(sums_path.read_text(encoding="utf-8"), version)
    binary = replace_one(BINARY_VERSION, version, binary, binary_path)
    for arch in ARCHES:
        binary = replace_one(binary_hash(arch), hashes[arch], binary, binary_path)
    # Every line is found before anything is written.
    binary_path.write_text(binary, encoding="utf-8", newline="\n")
    return True


def main(argv: list[str] | None = None) -> int:
    """Run from the command line."""
    parser = argparse.ArgumentParser(
        description="Move the pinned rclone release to a new version."
    )
    parser.add_argument("version", nargs="?", help="release to pin, such as 1.77.0")
    parser.add_argument(
        "sums", nargs="?", type=Path, help="the release's SHA256SUMS file"
    )
    parser.add_argument(
        "--show",
        metavar="ARCH",
        choices=ARCHES,
        help="print the pinned version and the SHA-256 for ARCH instead",
    )
    parser.add_argument("--binary", type=Path, default=BINARY, help="binary.py to use")
    args = parser.parse_args(argv)
    if args.show is not None and args.version is not None:
        parser.error("--show takes no version")
    if args.show is None and args.sums is None:
        parser.error("give a version and a SHA256SUMS file, or --show")

    try:
        if args.show is not None:
            print(*pinned(args.binary, args.show))
            return 0
        version = args.version.removeprefix("v")
        changed = bump(version, args.sums, args.binary)
    except (BumpError, OSError) as err:
        print(f"bump_rclone: {err}", file=sys.stderr)
        return 1

    print(f"Pinned rclone {version}" if changed else f"rclone {version} already pinned")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Read immutable build metadata, independently of workspace/profile data."""

from pathlib import Path

SHA_FILE = Path("/etc/xnobrain/sha.txt")
VERSION_FILE = Path("/etc/xnobrain/version.txt")


def _read_metadata_file(path: Path) -> str:
    try:
        with path.open(encoding="ascii") as stream:
            return stream.read(128).strip()
    except (OSError, UnicodeError):
        return ""


def read_build_sha() -> str:
    """Missing metadata is expected in source development and older images."""
    return _read_metadata_file(SHA_FILE)


def read_build_version() -> str:
    """Read immutable runtime version embedded by the image builder."""
    return _read_metadata_file(VERSION_FILE)

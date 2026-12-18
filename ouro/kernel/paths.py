import ntpath
from pathlib import PurePosixPath


def is_reserved_path(value: str) -> bool:
    # A drive prefix is not a valid component, even though ntpath skips it.
    return ":" in value or ntpath.isreserved(value)


def portable_relative_path(
    value: str,
    *,
    allow_backslash: bool = False,
    allow_trailing_slash: bool = False,
) -> PurePosixPath:
    """Parse a relative path whose meaning is stable on supported filesystems."""

    if "\\" in value and not allow_backslash:
        raise ValueError("path must use '/' separators")
    normalized = value.replace("\\", "/") if allow_backslash else value
    if allow_trailing_slash and normalized.endswith("/") and not normalized.endswith("//"):
        normalized = normalized[:-1]
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("path must be normalized and relative")
    if is_reserved_path(normalized):
        part = next(part for part in parts if is_reserved_path(part))
        raise ValueError(f"path component is not portable: {part}")
    return PurePosixPath(normalized)

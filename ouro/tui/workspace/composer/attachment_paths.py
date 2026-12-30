"""Prepare file sources from terminal pastes without interpreting shell commands."""

import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ouro.kernel.session import INPUT_REFERENCE_LIMIT
from ouro.kernel.values import new_id

PASTED_TEXT_ATTACHMENT_THRESHOLD = 4000
_PATH_TOKEN = re.compile(r""""[^"]*"|'[^']*'|(?:\\ |[^\s"'])+""")


@contextmanager
def pasted_text_file(text: str) -> Generator[Path]:
    """Keep one UTF-8 source alive for the ordinary attachment import operation."""
    with TemporaryDirectory(prefix="ouro-paste-") as directory:
        # System temporary roots may be aliases, such as /var on macOS. This
        # source is ours; external attachment paths still undergo link rejection.
        path = Path(directory).resolve(strict=True) / f"{new_id('pasted-text')}.txt"
        path.write_text(text, encoding="utf-8", newline="")
        yield path


def _pasted_path(token: str) -> Path | None:
    if not token.startswith("file:"):
        path = Path(token if os.name == "nt" else token.replace("\\ ", " "))
        return path if path.is_absolute() else None
    uri = urlsplit(token)
    if uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
        return None
    if os.name == "nt":
        if "|" in uri.path:  # pathlib also accepts the obsolete C| drive spelling.
            return None
        # Put the drive first so pathlib can decode both /C%3A/ and /%43:/.
        if not uri.path.startswith("//"):
            token = "file:" + uri.path.removeprefix("/")
    return Path.from_uri(token)


def pasted_files(value: str) -> tuple[Path, ...]:
    """Return files only when the entire paste unambiguously names local files."""
    if len(value) > 65536 or "\x00" in value:
        return ()
    value = value.strip()
    if not value:
        return ()
    if '"' in value or "'" in value or "\\ " in value:
        if _PATH_TOKEN.sub("", value).strip():
            return ()
        tokens = _PATH_TOKEN.findall(value)
    else:
        tokens = value.split()
    groups = [[value]]
    if 1 < len(tokens) <= INPUT_REFERENCE_LIMIT:
        groups.append(tokens)
    for group in groups:
        paths: list[Path] = []
        for token in group:
            token = token.strip()
            if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
                token = token[1:-1]
            try:
                path = _pasted_path(token)
                if path is None or not path.is_file():
                    break
            except OSError, ValueError:
                break
            paths.append(path)
        else:
            return tuple(paths)
    return ()

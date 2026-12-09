"""Path to an immutable Files request manifest."""

from __future__ import annotations

import re
from pathlib import Path

from ouro.core.errors import PersistenceError


def input_path(directory: Path, context_id: str) -> Path:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", context_id) is None:
        raise PersistenceError("invalid context identity")
    return directory / "request-content" / f"{context_id}.json"

import os
from pathlib import Path

MANAGED_DATA_DIRECTORIES: tuple[str, ...] = (
    "config",
    "resources",
    "skills",
    "credentials",
    "locks",
    "trash",
    "extensions",
)
MANAGED_DATA_FILES: tuple[str, ...] = (
    "ouro.db",
    "ouro.db-wal",
    "ouro.db-shm",
    "ouro.db-journal",
    "engine.json",
    "engine.lock",
    "engine.start.lock",
)


def resolve_home(home: str | Path | None = None) -> Path:
    """Resolve the selected local home without opening or initializing its data."""
    configured = home if home is not None else os.environ.get("OURO_HOME")
    root = Path(configured) if configured is not None else Path.home() / ".ouro"
    return root.expanduser().absolute()


def is_managed_data_path(home: str | Path | None, path: str | Path) -> bool:
    """Return True when *path* targets one of OURO's managed directories or state files."""
    destination = Path(path).expanduser().resolve()
    root = resolve_home(home).resolve()
    return any(
        destination.is_relative_to(root / directory) for directory in MANAGED_DATA_DIRECTORIES
    ) or destination in {root / name for name in MANAGED_DATA_FILES}

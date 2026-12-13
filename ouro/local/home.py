import os
from pathlib import Path


def resolve_home(home: str | Path | None = None) -> Path:
    """Resolve the selected local home without opening or initializing its data."""
    configured = home if home is not None else os.environ.get("OURO_HOME")
    root = Path(configured) if configured is not None else Path.home() / ".ouro"
    return root.expanduser().absolute()

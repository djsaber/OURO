from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, Protocol

from ouro.kernel.errors import ConfigError, PersistenceError
from ouro.local.home import resolve_home
from ouro.local.io import read_text_atomic, write_text_atomic
from ouro.local.locks import FileMutationLock
from ouro.local.permissions import restrict_to_user

DOMAIN_CONFIG_FILES = {
    "providers": "providers.json",
    "mcp": "mcp.json",
    "agents": "agents.json",
    "prompts": "prompts.json",
    "system_prompt": "prompts.json",
}


class ConfigMutationTimeout(ConfigError):
    """The bounded configuration transaction could not acquire its lock."""


class JsonConfigFile:
    """Read and atomically replace one of Ouro's JSON configuration files."""

    def __init__(self, root: str | Path | None = None, *, name: str = "config.json") -> None:
        self.root = resolve_home(root)
        self.path = self.root / "config" / name
        self._lock_path = self.root / "locks" / f"{Path(name).stem}-mutations.lock"

    def revision(self) -> tuple[int, int, int] | None:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ConfigError(f"could not inspect config file {self.path}: {exc}") from exc
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(read_text_atomic(self.path))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid config file {self.path}: {exc}") from exc
        except UnicodeError as exc:
            raise ConfigError(f"config file is not valid UTF-8: {self.path}") from exc
        except OSError as exc:
            raise ConfigError(f"could not read config file {self.path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"invalid config file {self.path}: expected object")
        if self.path.name == "config.json":
            obsolete = sorted(raw.keys() & DOMAIN_CONFIG_FILES.keys())
            if obsolete:
                locations = ", ".join(DOMAIN_CONFIG_FILES[key] for key in obsolete)
                raise ConfigError(
                    f"unsupported shared config sections: {', '.join(obsolete)}; "
                    f"use {locations} in a new home or remove the obsolete configuration"
                )
        return raw

    def write(self, raw: Mapping[str, Any]) -> None:
        with self.mutation():
            self._write_unlocked(raw)

    @contextmanager
    def edit(self) -> Generator[dict[str, Any]]:
        """Read once under the mutation lock and publish the document on success."""
        with self.mutation():
            document = self.read()
            yield document
            self._write_unlocked(document)

    @contextmanager
    def mutation(
        self, *, timeout: float = 10.0, cancel_event: threading.Event | None = None
    ) -> Generator[None]:
        """Bound acquisition, then finish one synchronous read-modify-write.

        Async callers must run the entire transaction in one worker, never hold
        this thread-reentrant lock across an await. Cancelling acquisition does
        not roll back a transaction that has already started.
        """
        lock = FileMutationLock(self._lock_path)
        if not lock.acquire(timeout=timeout, cancel_event=cancel_event):
            raise ConfigMutationTimeout("timed out waiting for configuration mutation")
        try:
            yield
        finally:
            lock.release()

    def _write_unlocked(self, raw: Mapping[str, Any]) -> None:
        try:
            text = json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"could not serialize config file {self.path}: {exc}") from exc
        try:
            write_text_atomic(
                self.path,
                text + "\n",
                protect=restrict_to_user
                if self.path.name in {"providers.json", "mcp.json"}
                else None,
            )
        except PersistenceError as exc:
            raise ConfigError(f"could not write config file {self.path}: {exc}") from exc


class _ConfigFileOwner(Protocol):
    _file: JsonConfigFile


def atomic_config_update[T: _ConfigFileOwner, **P, R](
    operation: Callable[Concatenate[T, P], R],
) -> Callable[Concatenate[T, P], R]:
    """Run a manager command as one locked read-validate-write transaction."""

    @wraps(operation)
    def wrapped(owner: T, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with owner._file.mutation():
            return operation(owner, *args, **kwargs)

    return wrapped

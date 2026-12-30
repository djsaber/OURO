"""Shared selection, capacity and loading state for a single reference menu."""

from abc import ABC, abstractmethod

from ouro.kernel.session import INPUT_REFERENCE_LIMIT
from ouro.tui.terminal.theme import TuiTheme

from .catalog import TuiCommandArgument


class ReferencePicker[K](ABC):
    command: str
    title: str
    heading: str

    def __init__(self, existing: int = 0) -> None:
        self.selected: list[K] = []
        self.limit = max(0, INPUT_REFERENCE_LIMIT - existing)
        self.loading = True

    @abstractmethod
    def arguments(self, query: str, theme: TuiTheme) -> tuple[TuiCommandArgument, ...]: ...

    @abstractmethod
    def key(self, value: str) -> K | None: ...

    def check_limit(self, count: int) -> None:
        if count > self.limit:
            raise ValueError(f"You can add at most {self.limit} more {self.title}")

    def toggle(self, value: str) -> None:
        key = self.key(value)
        if key is None:
            return
        if key in self.selected:
            self.selected.remove(key)
        else:
            self.check_limit(len(self.selected) + 1)
            self.selected.append(key)

    def chosen(self, current: TuiCommandArgument | None) -> tuple[K, ...]:
        key = self.key(current.value) if current else None
        keys = tuple(self.selected) or ((key,) if key is not None else ())
        self.check_limit(len(keys))
        return keys

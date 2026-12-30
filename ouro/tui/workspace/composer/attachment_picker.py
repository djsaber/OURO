"""Directory and selection state projected onto the shared composer command menu."""

import os
from dataclasses import dataclass
from pathlib import Path

from ouro.tui.terminal.theme import TuiTheme
from ouro.tui.workspace.composer.catalog import TuiCommandArgument

from .reference_picker import ReferencePicker


@dataclass(frozen=True, slots=True)
class AttachmentEntry:
    path: Path
    is_directory: bool


class AttachmentPicker(ReferencePicker[Path]):
    command = "@file"
    title = "files"

    def __init__(self, directory: Path, existing: int = 0) -> None:
        super().__init__(existing)
        self.directory = directory.absolute()
        self.heading = str(self.directory)
        self.entries: tuple[AttachmentEntry, ...] = ()

    @staticmethod
    def read_directory(directory: Path) -> tuple[AttachmentEntry, ...]:
        entries = []
        with os.scandir(directory) as children:
            for child in children:
                is_directory = child.is_dir(follow_symlinks=False)
                if is_directory or child.is_file(follow_symlinks=False):
                    entries.append(AttachmentEntry(Path(child.path), is_directory))
        return tuple(
            sorted(
                entries,
                key=lambda item: (not item.is_directory, item.path.name.casefold(), item.path.name),
            )
        )

    def directory_for(self, value: str) -> Path | None:
        if self.directory.parent != self.directory and value == str(self.directory.parent):
            return self.directory.parent
        return next(
            (
                entry.path
                for entry in self.entries
                if entry.is_directory and str(entry.path) == value
            ),
            None,
        )

    def key(self, value: str) -> Path | None:
        return next(
            (
                entry.path
                for entry in self.entries
                if not entry.is_directory and str(entry.path) == value
            ),
            None,
        )

    def arguments(self, query: str, theme: TuiTheme) -> tuple[TuiCommandArgument, ...]:
        needle = query.casefold().strip()
        arguments = []
        if not needle and self.directory.parent != self.directory:
            arguments.append(TuiCommandArgument(str(self.directory.parent), "", label=".."))
        for entry in self.entries:
            if needle not in entry.path.name.casefold():
                continue
            accent: str | None
            if entry.is_directory:
                label = entry.path.name
                accent = theme.text_primary
            else:
                selected = entry.path in self.selected
                label = entry.path.name
                accent = theme.accent if selected else None
            arguments.append(
                TuiCommandArgument(
                    str(entry.path),
                    "",
                    label=label,
                    accent=accent,
                    checked=None if entry.is_directory else entry.path in self.selected,
                )
            )
        return tuple(arguments)

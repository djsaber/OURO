"""Choose related conversation identities without loading any transcript."""

from ouro.serialization.input import InputSessionReference
from ouro.tui.runtime.models import SessionCatalogEntry
from ouro.tui.terminal.theme import TuiTheme

from .catalog import TuiCommandArgument


class SessionPicker:
    def __init__(self) -> None:
        self.options: dict[str, SessionCatalogEntry] = {}
        self.selected: dict[str, None] = {}
        self.loading = True

    def load(
        self, rows: tuple[SessionCatalogEntry, ...], existing: tuple[InputSessionReference, ...]
    ) -> None:
        attached = {ref.session_id for ref in existing}
        self.options = {
            row.session_id: row
            for row in sorted(rows, key=lambda item: item.side_source_id is not None)
            if row.session_id not in attached and not row.catalog_error
        }
        self.loading = False

    def toggle(self, item: TuiCommandArgument) -> None:
        if item.value in self.selected:
            del self.selected[item.value]
        else:
            self.selected[item.value] = None

    def references(self, current: TuiCommandArgument | None) -> tuple[InputSessionReference, ...]:
        keys = tuple(self.selected) or ((current.value,) if current else ())
        return tuple(
            InputSessionReference(session_id=key, title=self.options[key].title) for key in keys
        )

    def arguments(self, query: str, theme: TuiTheme) -> tuple[TuiCommandArgument, ...]:
        needle = query.casefold().strip()
        return tuple(
            TuiCommandArgument(
                key,
                theme.inline_separator.join(
                    (
                        "Side" if row.side_source_id else "Main",
                        row.status,
                        key[-8:],
                        *(("Archived",) if row.archived else ()),
                    )
                ),
                label=row.title,
                checked=key in self.selected,
                accent=theme.accent if key in self.selected else None,
            )
            for key, row in self.options.items()
            if needle in row.title.casefold()
            or needle in key.casefold()
            or needle in ("side" if row.side_source_id else "main")
        )

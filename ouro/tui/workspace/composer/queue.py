"""Presentation of queued user input and queue actions."""

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static

from ouro.tui.runtime.models import QueuedInput
from ouro.tui.terminal.presentation import file_counts, reference_labels
from ouro.tui.terminal.theme import theme_for
from ouro.tui.workspace.composer.popup import _trailing_badge


class QueuedInputPanel(VerticalScroll):
    """Show inputs waiting on an active Run; retain all pending inputs for withdrawal."""

    def __init__(self) -> None:
        super().__init__(id="queued-input-panel")
        self.display = False
        self._content = Static(id="queued-input-content")
        self.waiting = False
        self._inputs: tuple[QueuedInput, ...] = ()

    def compose(self) -> ComposeResult:
        yield self._content

    @property
    def inputs(self) -> tuple[QueuedInput, ...]:
        return self._inputs

    def refresh_theme(self) -> None:
        self.set_inputs(self._inputs, waiting=self.waiting)

    def on_resize(self, event: events.Resize) -> None:
        self.set_inputs(self._inputs, waiting=self.waiting)

    def set_inputs(self, inputs: tuple[QueuedInput, ...], *, waiting: bool = False) -> None:
        self.waiting = waiting
        with self.app.batch_update():
            self._inputs = inputs
            if not inputs or not waiting:
                self.display = False
                return
            self.display = True
            theme = theme_for(self)
            content = Text()
            for index, item in enumerate(inputs, start=1):
                label = "Follow-up" if item.mode == "follow_up" else "Guide"
                tone = theme.accent if item.mode == "follow_up" else theme.accent_bright
                prompt = " ↵ ".join(
                    line.strip() for line in item.payload.get("text", "").splitlines()
                )
                row = Text(f"{index}. {label}", style=tone)
                row.append(
                    theme.inline_separator,
                    style=theme.text_lowlight,
                )
                row.append(prompt, style=theme.text_emphasis)
                badge = queued_badge(item)
                if badge:
                    row = _trailing_badge(
                        row, badge, self.scrollable_content_region.width, theme.accent
                    )
                content.append_text(row)
                elements = sorted(
                    (
                        *item.payload.get("attachments", ()),
                        *item.payload.get("skills", ()),
                        *item.payload.get("sessions", ()),
                    ),
                    key=lambda element: (element.get("text_offset", 0), element.get("order", 0)),
                )
                if elements:
                    content.append("\n")
                    content.append(
                        reference_labels(
                            element.get("title") or element["name"] for element in elements
                        ),
                        theme.accent,
                    )
                if index < len(inputs):
                    content.append("\n")
            self._content.update(content)
            self.scroll_end(animate=False)


def queued_badge(item: QueuedInput) -> str:
    files = item.payload.get("attachments", ())
    uploads = (
        sum(f["kind"] == "upload" for f in files)
        if files
        else len(item.payload.get("resource_ids", ()))
    )
    references = sum(f["kind"] == "reference" for f in files)
    return file_counts(uploads, references)

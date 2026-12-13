"""Textual 8 adapters for the lifetime of rendered rows and editor caches."""

import asyncio
from collections.abc import Callable, Iterable, Sequence

from rich.console import Console
from rich.segment import Segment
from textual import events
from textual._compositor import Compositor
from textual.cache import LRUCache
from textual.events import Key
from textual.geometry import Region, Size
from textual.message import Message
from textual.messages import Prune
from textual.screen import Screen
from textual.strip import Strip


class _CompositorStrip(Strip):
    """Frame-owned composition fragments, without persistent transform caches.

    Only divide/crop/render are used after the widget-to-compositor boundary.
    Full rows borrow native encoding caches; real cuts own just their segments.
    """

    __slots__ = ("_source",)

    def __init__(self, source: Strip) -> None:
        self._initialize(source._segments, source.cell_length, source)

    def _initialize(self, segments: list[Segment], width: int, source: Strip | None = None) -> None:
        self._source = source
        self._segments = segments
        self._cell_length = width
        self._render_cache = None
        self._link_ids = None
        self._cell_count = None

    def divide(self, cuts: Iterable[int]) -> Sequence[Strip]:
        cuts = tuple(cut for cut in cuts if cut <= self.cell_length)
        if cuts == (self.cell_length,):
            return (self,)
        parts = []
        start = 0
        for segments, end in zip(Segment.divide(self._segments, cuts), cuts, strict=False):
            part = _CompositorStrip.__new__(_CompositorStrip)
            part._initialize(segments, end - start)
            parts.append(part)
            start = end
        return parts

    def crop(self, start: int, end: int | None = None) -> Strip:
        start = max(0, start)
        end = self.cell_length if end is None else min(self.cell_length, end)
        if start == 0 and end == self.cell_length:
            return self
        if end <= start:
            part = _CompositorStrip.__new__(_CompositorStrip)
            part._initialize([], 0)
            return part
        return self.divide((start, end))[-1] if start else self.divide((end,))[0]

    def render(self, console: Console) -> str:
        return self._source.render(console) if self._source is not None else super().render(console)


class TuiCompositor(Compositor):
    """Preserve native composition while releasing transient widget rows promptly."""

    def _get_renders(
        self, crop: Region | None = None
    ) -> Iterable[tuple[Region, Region, list[Strip]]]:
        for region, clip, strips in super()._get_renders(crop):
            yield (
                region,
                clip,
                [_CompositorStrip(line) if type(line) is Strip else line for line in strips],
            )


class RenderLineCache(LRUCache[tuple, Strip]):
    """Keep TextArea's LRU policy but detach its ring when edits invalidate it."""

    def clear(self) -> None:
        # Textual drops the dictionary and head without unlinking the ring. On
        # every keystroke that leaves old rows and their caches for cyclic GC.
        for link in self._cache.values():
            link[0] = link[1] = None
        super().clear()


class RangeSelectionOnly:
    """Preserve pointer range selection while disabling full-widget selection."""

    def text_select_all(self) -> None:
        """Ignore chained-click select-all requests from Textual."""


def normalize_windows_alt_key(event: Key, *, alt_pressed: bool) -> Key:
    """Restore Alt when the Windows console reports only the produced character."""

    if not alt_pressed or "alt" in event.key.split("+"):
        return event
    return Key(f"alt+{event.key}", event.character)


class MessageCopyRequested(Message):
    """A message frame requested a verbatim copy of its source text."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text


class HostScreen(Screen):
    """Own Host-level lifecycle and page-selection interactions."""

    DEFAULT_CSS = """
    HostScreen > .screen--selection {
        color: transparent;
        background: transparent;
        text-style: reverse;
    }
    """

    def __init__(
        self,
        on_prune: Callable[[], None],
        on_resize: Callable[[Size], None] | None = None,
        *,
        clipboard_writer: Callable[[str], None],
    ) -> None:
        super().__init__(id="_default")
        self._compositor = TuiCompositor()
        self._on_host_prune = on_prune
        self._on_host_resize = on_resize
        self._clipboard_writer = clipboard_writer

    async def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 3 or not (selected_text := self.get_selected_text()):
            return
        event.prevent_default()
        event.stop()
        if await self.copy_text(selected_text):
            self.clear_selection()

    async def on_message_copy_requested(self, message: MessageCopyRequested) -> None:
        message.stop()
        await self.copy_text(message.text)

    async def copy_text(self, text: str) -> bool:
        try:
            await asyncio.to_thread(self._clipboard_writer, text)
        except OSError as exc:
            self.notify(str(exc), severity="error", markup=False)
            return False
        self.app.copy_to_clipboard(text)
        self.notify("Copied to clipboard", markup=False)
        return True

    async def on_prune(self, event: Prune) -> None:
        self._on_host_prune()
        await super().on_prune(event)

    def on_resize(self, event: events.Resize) -> None:
        if self._on_host_resize is not None:
            self._on_host_resize(event.size)

"""Unicode prose wrapping at the Rich presentation boundary."""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from itertools import accumulate, pairwise

from rich._wrap import divide_line
from rich.cells import cell_len, chop_cells, set_cell_size
from rich.console import Console, ConsoleOptions, JustifyMethod, OverflowMethod
from rich.containers import Lines
from rich.control import strip_control_codes
from rich.measure import Measurement
from rich.text import Text
from textual._cells import cell_width_to_column_index
from textual._wrap import compute_wrap_offsets
from textual.document._document import Location
from textual.document._wrapped_document import WrappedDocument
from textual.expand_tabs import get_tab_widths
from textual.geometry import Offset
from unicode_segmentation_rs import line_break_units

_SINGLE_LINE_TRANSLATION = str.maketrans("\r\n\t", "   ")


def wrap_offsets(text: str, width: int) -> list[int]:
    """Return source offsets for a single, tab-expanded line.

    Unicode defines legal breaks. Rich measures Unicode cells and folds
    overlong units at grapheme boundaries without changing the source.
    """
    if width <= 0 or cell_len(text) <= width:
        return []
    offsets: list[int] = []
    position = cells = 0
    for unit in line_break_units(text):
        # Trailing spaces advance the cursor but do not force a line break.
        word = unit.rstrip()
        if unit.isascii() and unit.isprintable():
            unit_width = len(word)
            advance = len(unit)
        else:
            unit_width = cell_len(word)
            advance = unit_width if word == unit else cell_len(unit)
        if cells and cells + unit_width > width:
            offsets.append(position)
            cells = 0
        if unit_width > width:
            parts = [part for part in chop_cells(unit, width) if part]
            offsets.extend(position + offset for offset in accumulate(map(len, parts[:-1])))
            cells = cell_len(parts[-1])
        else:
            cells += advance
        position += len(unit)
    return offsets


def wrap_plain_lines(source: str, width: int) -> list[str]:
    """Apply ProseText's wrapping policy to unstyled text without span objects.

    Rich owns ASCII word folding and cell clipping; Unicode prose uses the same
    break offsets as ProseText. Only tab-bearing lines need Rich's tab expansion.
    """
    source = strip_control_codes(source)
    ascii_source = source.isascii()
    wrapped: list[str] = []
    for line in source.split("\n"):
        if "\t" in line:
            tabbed = Text(line)
            tabbed.expand_tabs(8)
            line = tabbed.plain
        offsets = divide_line(line, width) if ascii_source else wrap_offsets(line, width)
        for start, end in pairwise((0, *offsets, len(line))):
            section = line[start:end]
            if len(section) > width:
                excess = min(len(section) - width, len(section) - len(section.rstrip()))
                if excess:
                    section = section[:-excess]
            if cell_len(section) > width:
                section = set_cell_size(section, width)
            wrapped.append(section)
    return wrapped


class ProseText(Text):
    """Rich Text with Unicode line boundaries and unchanged span semantics."""

    @classmethod
    def from_text(cls, text: Text) -> ProseText:
        return cls(
            text.plain,
            style=text.style,
            justify=text.justify,
            overflow=text.overflow,
            no_wrap=text.no_wrap,
            end=text.end,
            tab_size=text.tab_size,
            spans=text.spans.copy(),
        )

    def copy(self) -> ProseText:
        return self.from_text(self)

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        measurement = super().__rich_measure__(console, options)
        if self.plain.isascii() or self.no_wrap:
            return measurement
        minimum = max(
            (
                cell_len(unit.rstrip())
                for line in self.plain.splitlines()
                for unit in line_break_units(line)
            ),
            default=0,
        )
        return Measurement(minimum, measurement.maximum)

    def wrap(
        self,
        console: Console,
        width: int,
        *,
        justify: JustifyMethod | None = None,
        overflow: OverflowMethod | None = None,
        tab_size: int = 8,
        no_wrap: bool | None = None,
    ) -> Lines:
        if (
            self.plain.isascii()
            or (self.no_wrap if no_wrap is None else no_wrap)
            or (overflow or self.overflow or "fold") != "fold"
        ):
            return super().wrap(
                console,
                width,
                justify=justify,
                overflow=overflow,
                tab_size=tab_size,
                no_wrap=no_wrap,
            )
        lines = Lines()
        for line in self.split(allow_blank=True):
            line.expand_tabs(tab_size)
            for section in line.divide(wrap_offsets(line.plain, width)):
                section.rstrip_end(width)
                lines.extend(section.wrap(console, width, justify=justify, no_wrap=True))
        return lines


def _word_boundary(source: str, offset: int) -> bool:
    """Recognize plain word starts and adjacent Han characters at known wraps."""
    left, right = source[offset - 1], source[offset]
    if left == " ":
        return offset >= 2 and source[offset - 2].isalnum() and right.isalpha()
    return "\u4e00" <= left <= "\u9fff" and "\u4e00" <= right <= "\u9fff"


class ProseDocument(WrappedDocument):
    """Keep Textual's document, editing and navigation; replace only wrapping.

    Textual 8 exposes no wrap-policy callback. Its geometry caches are owned
    here so edits reflow only changed source lines; subsequent rows only have
    their visual indices updated. No dependency globals are patched.
    """

    def wrap(self, width: int, tab_width: int | None = None) -> None:
        self._ascii_only = all(line.isascii() for line in self.document.lines)
        if self._ascii_only:
            super().wrap(width, tab_width)
            return
        self._width = width
        if tab_width is not None:
            self._tab_width = tab_width
        self._wrap_offsets = []
        self._tab_width_cache = []
        self._offset_to_line_info = []
        self._line_index_to_offsets = []
        self._replace_lines(0, 0, self.document.line_count)

    def wrap_range(self, start: Location, old_end: Location, new_end: Location) -> None:
        last_shared_line = min(len(self._wrap_offsets), self.document.line_count) - 1
        first = min(max(0, min(start[0], old_end[0])), last_shared_line)
        old_stop = min(max(first, start[0], old_end[0]) + 1, len(self._wrap_offsets))
        new_stop = min(max(first, new_end[0]) + 1, self.document.line_count)
        if first == start[0] == old_end[0] == new_end[0] and self._wrap_offsets[first]:
            source = self.document.get_line(first)
            column = min(start[1], old_end[1])
            # A change between ASCII and Unicode changes the wrapping policy
            # for the whole line. Tabs also depend on earlier source columns.
            same_policy = (
                self._ascii_only or start == old_end
                if source.isascii()
                else not source[:column].isascii()
            )
            if same_policy and "\t" not in source and self._rewrap_suffix(first, source, column):
                return
        if all(self.document.get_line(index).isascii() for index in range(first, new_stop)):
            super().wrap_range(start, old_end, new_end)
            return
        # Until the next full wrap a deletion might remove the last Unicode character.
        self._ascii_only = False
        self._replace_lines(first, old_stop, new_stop)

    def _rewrap_suffix(self, row: int, source: str, column: int) -> bool:
        """Restart at a complete word before the edited visual row, never within a fold."""
        offsets = self._wrap_offsets[row]
        # Require two unchanged word boundaries. A fold inside one long unit
        # can move when its end is edited, even several visual rows later.
        found = False
        for index in range(bisect_left(offsets, column) - 1, -1, -1):
            start = offsets[index]
            if _word_boundary(source, start):
                if found:
                    break
                found = True
        else:
            return False
        tail = source[start:]
        breaks = (
            compute_wrap_offsets(tail, self._width, self._tab_width)
            if source.isascii()
            else wrap_offsets(tail, self._width)
        )
        offsets[index + 1 :] = [start + pos for pos in breaks]
        self._tab_width_cache[row] = [0]
        if len(offsets) + 1 != len(self._line_index_to_offsets[row]):
            self._reindex(row)
        return True

    def location_to_offset(self, location: Location) -> Offset:
        row, column = location
        row = min(max(row, 0), len(self._line_index_to_offsets) - 1)
        section = bisect_right(self.get_offsets(row), column)
        y = self._line_index_to_offsets[row][section]
        start, expanded, ends = self._expanded_section(row, section)
        if column >= start + len(ends):
            return Offset(cell_len(expanded), y)
        expanded_column = ends[column - start - 1] if column > start else 0
        return Offset(cell_len(expanded[:expanded_column]), y)

    def get_target_document_column(self, line_index: int, x_offset: int, y_offset: int) -> int:
        start, expanded, ends = self._expanded_section(line_index, y_offset)
        column = bisect_right(
            ends,
            cell_width_to_column_index(expanded, x_offset, self._tab_width),
        )
        if y_offset not in (-1, len(self.get_offsets(line_index))):
            column = min(column, len(ends) - 1)
        return start + column

    def _expanded_section(self, row: int, section: int) -> tuple[int, str, Sequence[int]]:
        source = self.document.get_line(row)
        offsets = self.get_offsets(row)
        if section < 0:
            section += len(offsets) + 1
        start = offsets[section - 1] if section else 0
        end = offsets[section] if section < len(offsets) else len(source)
        if "\t" not in source:
            return start, source[start:end], range(1, end - start + 1)
        tabs_before = source[:start].count("\t")
        expanded, ends = _expand_tabs(source[start:end], self.get_tab_widths(row)[tabs_before:])
        return start, expanded, ends

    def _replace_lines(self, first: int, old_stop: int, new_stop: int) -> None:
        offsets: list[list[int]] = []
        tab_widths: list[list[int]] = []
        for index in range(first, new_stop):
            source = self.document.get_line(index)
            sections = get_tab_widths(source, self._tab_width)
            tab_widths.append([size for _, size in sections])
            if not self._width:
                offsets.append([])
            elif source.isascii():
                offsets.append(
                    compute_wrap_offsets(
                        source,
                        self._width,
                        self._tab_width,
                        precomputed_tab_sections=sections,
                    )
                )
            elif "\t" not in source:
                offsets.append(wrap_offsets(source, self._width))
            else:
                expanded, ends = _expand_tabs(source, tab_widths[-1])
                offsets.append(
                    sorted(
                        {
                            bisect_right(ends, offset)
                            for offset in wrap_offsets(expanded, self._width)
                            if 0 < bisect_right(ends, offset) < len(source)
                        }
                    )
                )
        self._wrap_offsets[first:old_stop] = offsets
        self._tab_width_cache[first:old_stop] = tab_widths
        # Following visual rows keep their indices when each edited line
        # still occupies the same number of rows, even if its breaks moved.
        if old_stop != new_stop or any(
            len(breaks) + 1 != len(self._line_index_to_offsets[index])
            for index, breaks in enumerate(offsets, first)
        ):
            self._reindex(first)

    def _reindex(self, first: int) -> None:
        visual_start = (
            self._line_index_to_offsets[first][0]
            if first < len(self._line_index_to_offsets)
            else len(self._offset_to_line_info)
        )
        del self._offset_to_line_info[visual_start:]
        del self._line_index_to_offsets[first:]
        for index in range(first, len(self._wrap_offsets)):
            height = len(self._wrap_offsets[index]) + 1
            self._line_index_to_offsets.append(list(range(visual_start, visual_start + height)))
            self._offset_to_line_info.extend((index, section) for section in range(height))
            visual_start += height


def _expand_tabs(source: str, tab_widths: list[int]) -> tuple[str, list[int]]:
    """Expand Textual's fixed tab widths and retain source-column boundaries."""
    parts = source.split("\t")
    expanded: list[str] = []
    lengths: list[int] = []
    for index, part in enumerate(parts):
        expanded.append(part)
        lengths.extend([1] * len(part))
        if index < len(parts) - 1:
            size = tab_widths[index]
            expanded.append(" " * size)
            lengths.append(size)
    return "".join(expanded), list(accumulate(lengths))

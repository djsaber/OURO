from bisect import bisect_right
from collections.abc import Callable
from dataclasses import replace
from typing import cast

from rich.style import Style
from textual import events
from textual.app import ComposeResult
from textual.color import Color
from textual.containers import Vertical
from textual.css.styles import RulesMap
from textual.screen import ModalScreen, Screen
from textual.strip import Strip
from textual.style import Style as VisualStyle
from textual.visual import Visual, VisualType
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, label_text, theme_for
from ouro.tui.ui.inputs import TuiInput
from ouro.tui.ui.menu_parts import (
    Choice,
    MenuLoading,
    _choice_prompt,
    _ChoiceGroupHeader,
    _ChoiceGroupHeaderText,
    _ChoiceRowTable,
    _ChoiceRowVisual,
    _MenuRow,
    group_header,
    grouped_choice_options,
)


class ChoiceList(OptionList):
    """Option list with a local foreground projection for theme previews."""

    _accent_preview: Color | None = None

    def _get_visual(self, option: Option) -> Visual:
        if isinstance(option._prompt, _ChoiceRowTable | _MenuRow):
            if option._visual is None:
                option._visual = _ChoiceRowVisual(self, option._prompt)
            return option._visual
        return super()._get_visual(option)

    def set_accent_preview(self, color: Color | None) -> None:
        if color == self._accent_preview:
            return
        self._accent_preview = color
        self.refresh()

    def get_component_rich_style(
        self, *names: str, partial: bool = False, default: Style | None = None
    ) -> Style:
        style = super().get_component_rich_style(*names, partial=partial, default=default)
        if self._accent_preview is None or "option-list--option-highlighted" not in names:
            return style
        return style + Style(color=self._accent_preview.rich_color)

    def __init__(self) -> None:
        super().__init__(id="choice-list", classes="grouped-menu-list")
        self.filtered: dict[str, Choice] = {}
        self.groups: list[int] = []
        self.enabled: list[int] = []
        self.editing: str | None = None
        self.matches = matches_filter
        self.mark: Callable[[Choice], Choice] | None = None
        self._catalog: tuple[Choice, ...] = ()
        self._paint_styles: dict[Option, set[VisualStyle]] = {}
        self._needle = ""
        self.theme_data = DEFAULT_TUI_THEME

    async def _on_click(self, event: events.Click) -> None:
        if event.button == 3:
            event.prevent_default()
            event.stop()

    def show_rows(
        self,
        choices: tuple[Choice, ...],
        needle: str,
        theme: TuiTheme,
        loading: MenuLoading,
        preferred_value: str | None,
        position: int | None = None,
    ) -> None:
        needle = needle.strip().casefold()
        if (
            self.mark is not None
            or self.matches is not matches_filter
            or theme is not self.theme_data
            or needle != self._needle
            or choices != self._catalog
        ):
            self._update_rows(choices, needle, theme, loading)
        self._catalog, self._needle = choices, needle
        if preferred_value in self.filtered and not self.filtered[preferred_value].disabled:
            self.highlighted = self.get_option_index(preferred_value)
        elif self.enabled:
            self.highlighted = self.enabled[min(position or 0, len(self.enabled) - 1)]
        else:
            self.highlighted = None

    def _update_rows(
        self, choices: tuple[Choice, ...], needle: str, theme: TuiTheme, loading: MenuLoading
    ) -> None:
        candidates = (
            self.filtered.values()
            if self.matches is matches_filter
            and choices is self._catalog
            and needle.startswith(self._needle)
            else choices
        )
        filtered = tuple(c for c in candidates if self.matches(c, needle)) if needle else choices
        if self.mark:
            filtered = tuple(map(self.mark, filtered))
        loading.rows = {c.value for c in filtered if c.loading}
        previous = self.filtered
        self.filtered = {c.value: c for c in filtered}
        if (
            theme is self.theme_data
            and len(filtered) == len(previous)
            and all(
                a is b or (a.value, a.group) == (b.value, b.group)
                for a, b in zip(previous.values(), filtered, strict=True)
            )
        ):
            reindex = False
            for index, c in enumerate(filtered):
                prior = previous[c.value]
                if prior is c:
                    continue
                if c.group and prior.group_trailing != c.group_trailing:
                    if not index or filtered[index - 1].group != c.group:
                        self._paint_at(
                            self.get_option_index(c.value) - 1, group_header(c, theme.accent, theme)
                        )
                    prior = replace(prior, group_trailing=c.group_trailing)
                if prior.disabled != c.disabled:
                    self.get_option(c.value).disabled = c.disabled
                    reindex = True
                if prior != c:
                    self.redraw(c.value, loading)
        else:
            reindex = True
            self.theme_data = theme
            self._paint_styles.clear()
            self.set_options(
                grouped_choice_options(
                    filtered, group_accent=theme.accent, theme=theme, spinner_frame=loading.frame
                )
            )
            for key in loading.values:
                self.redraw(key, loading)
        if reindex:
            self.enabled.clear()
            self.groups.clear()
            group = None
            for index, option in enumerate(self.options):
                if not option.disabled and option.id is not None:
                    self.enabled.append(index)
                    choice = self.filtered[option.id]
                    if group != choice.group:
                        self.groups.append(index)
                        group = choice.group

    @property
    def grouped(self) -> bool:
        return len(self.groups) > 1

    def redraw(self, key: str | None, loading: MenuLoading) -> None:
        if key is None or key == self.editing or key not in self.filtered:
            return
        choice = self.filtered[key]
        if key in loading.values:
            choice = replace(choice, loading=True)
        self.paint(
            key,
            _choice_prompt(
                choice,
                group_accent=self.theme_data.accent,
                spinner_frame=loading.frame,
                theme=self.theme_data,
            ),
        )

    def _get_option_render(self, option: Option, style: VisualStyle) -> list[Strip]:
        self._paint_styles.setdefault(option, set()).add(style)
        return super()._get_option_render(option, style)

    def paint(self, key: str, prompt: VisualType) -> None:
        self._paint_at(self.get_option_index(key), prompt)

    def _paint_at(self, index: int, prompt: VisualType) -> None:
        """Discard only this option's strips when its height stays constant."""
        option = self.get_option_at_index(index)
        padding = self.get_component_styles("option-list--option").padding
        width = self.scrollable_content_region.width - padding.width
        height = self._line_cache.heights.get(index)
        option._set_prompt(prompt)
        if (
            width <= 0
            or height is None
            or height != self._get_visual(option).get_height(cast(RulesMap, self.styles), width)
        ):
            self._clear_caches()
            return
        for style in self._paint_styles.pop(option, ()):
            self._option_render_cache.discard((option, style, padding))
        self.refresh_lines(self._line_cache.index_to_line[index], height)

    def move(self, direction: int, *, group: bool = False) -> None:
        previous = self.highlighted
        if group:
            if not self.groups:
                return
            i = max(0, bisect_right(self.groups, previous or 0) - 1)
            self.highlighted = (
                self.groups[(i + direction) % len(self.groups)]
                if previous is not None
                else self.groups[0]
            )
        elif direction < 0:
            self.action_cursor_up()
        else:
            self.action_cursor_down()
        current = self.highlighted
        if (
            previous is not None
            and current
            and current < previous
            and is_group_header(self.get_option_at_index(current - 1))
        ):
            self.scroll_relative(y=-1, animate=False, force=True, immediate=True)

    def position(self) -> int | None:
        return (
            bisect_right(self.enabled, self.highlighted) - 1
            if self.highlighted is not None
            else None
        )


def is_group_header(option: Option) -> bool:
    return (
        option.id is None
        and option.disabled
        and isinstance(option.prompt, (_ChoiceGroupHeader, _ChoiceGroupHeaderText))
    )


def matches_filter(choice: Choice, normalized_needle: str) -> bool:
    return (
        not normalized_needle
        or normalized_needle in choice.label.casefold()
        or normalized_needle in choice.search_alias.casefold()
        or normalized_needle in choice.value.casefold()
        or normalized_needle in choice.description.casefold()
        or normalized_needle in choice.group.casefold()
        or normalized_needle in choice.trailing.casefold()
        or normalized_needle in choice.trailing_badge.casefold()
    )


class MenuPanel[ScreenResultT = str](ModalScreen[ScreenResultT | None]):
    """Size the menu frame and restore it when a child closes."""

    _title: str
    _description: str
    _placeholder: str | None
    _accent_preview: Color | None
    _child_background: Color | None
    _list: ChoiceList

    MIN_LIST_HEIGHT = 5
    MAX_LIST_HEIGHT = 20
    MENU_CHROME_HEIGHT = 7

    def compose(self) -> ComposeResult:
        with Vertical(id="choice-panel"):
            yield Static(label_text(self._title, theme=theme_for(self)), id="choice-title")
            description = Static(self._description, id="choice-description", markup=False)
            description_height = self._description_height(self.app.size.height)
            description.styles.max_height = description_height
            description.display = bool(description_height)
            yield description
            yield from self._context_widgets()
            filter_input = self._filter_input()
            filter_input.display = self._placeholder is not None
            yield filter_input
            choice_list = self._list
            choice_list.styles.margin = (int(self._placeholder is None), 0, 0, 0)
            choice_list.styles.max_height = self._responsive_list_height(self.app.size.height)
            yield choice_list
            yield Static("", id="choice-hint")

    def _context_widgets(self) -> ComposeResult:
        return ()

    def _filter_input(self) -> Input:
        return TuiInput(
            placeholder=self._placeholder or "", id="choice-filter", select_on_focus=False
        )

    def _set_filter_visible(self, visible: bool) -> None:
        self.query_one("#choice-filter", Input).display = visible
        self.query_one("#choice-list", OptionList).styles.margin = (int(not visible), 0, 0, 0)

    def _focus_menu(self) -> None:
        filter_input = self.query_one("#choice-filter", Input)
        if filter_input.display:
            filter_input.focus()
        else:
            self.query_one("#choice-list", OptionList).focus()

    def on_resize(self, event: events.Resize) -> None:
        self.update_description(self._description)

    @property
    def _menu_chrome_height(self) -> int:
        return self.MENU_CHROME_HEIGHT - (2 if self._placeholder is None else 0)

    def _description_height(self, viewport_height: int) -> int:
        return (
            min(
                3 + self._description.count("\n"),
                max(0, viewport_height - self._menu_chrome_height - self.MIN_LIST_HEIGHT),
            )
            if self._description
            else 0
        )

    def _responsive_list_height(self, viewport_height: int) -> int:
        responsive_panel_height = viewport_height * 4 // 5
        description_height = self._description_height(viewport_height)
        list_height = responsive_panel_height - self._menu_chrome_height - description_height
        return max(
            self.MIN_LIST_HEIGHT, min(self.MAX_LIST_HEIGHT - description_height, list_height)
        )

    def update_description(self, description: str) -> None:
        self._description = description.strip()
        widget = self.query_one("#choice-description", Static)
        if widget.content != self._description:
            widget.update(self._description)
        description_height = self._description_height(self.app.size.height)
        widget.styles.max_height = description_height
        widget.display = bool(description_height)
        self.query_one("#choice-list", OptionList).styles.max_height = self._responsive_list_height(
            self.app.size.height
        )

    def preview_accent(self, accent: str) -> None:
        color = Color.parse(accent)
        if color == self._accent_preview:
            return
        self._accent_preview = color
        title = self.query_one("#choice-title", Static)
        title.styles.color = color
        self._list.set_accent_preview(color)

    def clear_accent_preview(self) -> None:
        if self._accent_preview is None or not self.is_mounted:
            self._accent_preview = None
            return
        self._accent_preview = None
        title = self.query_one("#choice-title", Static)
        title.styles.color = None
        self._list.set_accent_preview(None)

    def _hide_for_child(self) -> None:
        self.query_one("#choice-panel", Vertical).display = False
        self._child_background = self.styles.background
        self.styles.background = Color(0, 0, 0, 0)

    def on_screen_resume(self) -> None:
        self._restore_after_child()

    def _on_current_screen_changed(self, screen: Screen) -> None:
        if screen is self:
            # Restore visibility before a pending repaint can overtake ScreenResume.
            self._restore_after_child()

    def _restore_after_child(self) -> None:
        background = self._child_background
        if background is None:
            return
        self._child_background = None
        self.styles.background = background
        self.query_one("#choice-panel", Vertical).display = True
        self._focus_menu()

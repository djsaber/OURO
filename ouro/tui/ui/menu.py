import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from functools import partial
from typing import Unpack, cast

from rich.text import Text
from textual.app import App
from textual.binding import Binding
from textual.color import Color
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.worker import Worker, WorkerCancelled

from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, label_text, theme_for
from ouro.tui.ui.menu_list import ChoiceList, MenuPanel
from ouro.tui.ui.menu_parts import (
    Choice,
    ChoicePageOptions,
    ChoiceRefreshHandler,
    MenuDestination,
    MenuLoading,
    ScreenResult,
    _SavedPage,
)


class ChoiceScreen[ScreenResultT = str](MenuPanel[ScreenResultT]):
    """Navigate a stack of pages on one menu panel."""

    DEFAULT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Enter select", "Esc close")
    )
    BACK_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Enter select", "Esc back")
    )
    TOGGLE_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Enter toggle", "Esc back")
    )

    BINDINGS = [
        Binding("tab", "switch_domain", "Switch domain", show=False, priority=True),
        Binding("up", "previous_choice", "Previous", show=False, priority=True),
        Binding("down", "next_choice", "Next", show=False, priority=True),
        Binding("left", "previous_group", "Previous group", show=False, priority=True),
        Binding("right", "next_group", "Next group", show=False, priority=True),
        Binding("enter", "accept_choice", "Select", show=False, priority=True),
        Binding("escape", "cancel", "Close", show=False),
    ]

    def __init__(
        self, *, navigation_id: MenuDestination | None = None, **page: Unpack[ChoicePageOptions]
    ) -> None:
        super().__init__()

        self._page_stack: list[_SavedPage] = []
        self._is_child = False
        self._child_background: Color | None = None
        self._pending_selections: set[tuple[int, str]] = set()
        self._hint: str | None = None
        self._accent_preview: Color | None = None
        self._highlight_callback_pending = False
        self.progress = MenuLoading(self, self._paint_loading)
        self._list = ChoiceList()
        self._set_page(navigation_id, page)

    def _set_page(self, navigation_id: MenuDestination | None, page: ChoicePageOptions) -> None:
        self._settings = page
        self._navigation_id = navigation_id
        self._choices = page["choices"]
        self._description = page.get("description", "").strip()
        self._title = page["title"]
        self._placeholder = page["placeholder"]
        self._on_tab = page.get("on_tab")
        self._on_refresh = page.get("on_refresh")
        self._on_highlight = page.get("on_highlight")
        self._on_adjust = page.get("on_adjust")

    @property
    def navigation_id(self) -> MenuDestination | None:
        return self._navigation_id

    @property
    def navigation_root_id(self) -> MenuDestination | None:
        return self._page_stack[0]["navigation_id"] if self._page_stack else self._navigation_id

    @property
    def page_revision(self) -> int:
        return self.progress.revision

    @property
    def page_title(self) -> str:
        return self._title

    def _show_hint(self, hint: str | None = None) -> None:
        self._hint = hint
        self._render_hint()

    def _render_hint(self) -> None:
        hint = self._resolved_hint(self._hint)
        active = self.progress.values
        if active and not any(
            key in self._list.filtered and key != self._list.editing for key in active
        ):
            hint = f"{theme_for(self).spinner_frames[self.progress.frame]} {hint}"
        widget = self.query_one("#choice-hint", Static)
        if widget.content != hint:
            widget.update(hint, layout=False)

    def _paint_loading(self, keys: set[str | None]) -> None:
        for key in keys:
            self._list.redraw(key, self.progress)
        self._render_hint()

    def loading_choice(self, value: str | None = None) -> AbstractContextManager[None]:
        return self.progress.track(value)

    def _resolved_hint(self, hint: str | None = None) -> str:
        resolved = (
            hint
            or self._settings.get("interaction_hint")
            or (self.BACK_HINT if self._page_stack or self._is_child else self.DEFAULT_HINT)
        )
        separator = theme_for(self).inline_separator
        resolved = resolved.replace(DEFAULT_TUI_THEME.inline_separator, separator)
        if not self._list.grouped:
            resolved = resolved.replace(f"←/→ group{separator}", "")
        return resolved

    def on_mount(self) -> None:
        self.app.screen_change_signal.subscribe(
            self, self._on_current_screen_changed, immediate=True
        )

        self._refresh_options(needle="", preferred_value=self._settings.get("initial_value"))
        self._focus_menu()

    def on_unmount(self) -> None:
        self.progress.stop()

    def replace_page(
        self,
        *,
        navigation_id: MenuDestination | None = None,
        filter_value: str = "",
        **page: Unpack[ChoicePageOptions],
    ) -> None:
        if not self._accepts_choice_updates():
            return
        self.clear_accent_preview()
        self.progress.revision += 1
        self.progress.values.clear()
        self._set_page(navigation_id, page)
        self.query_one("#choice-title", Static).update(
            label_text(self._title, theme=theme_for(self))
        )
        self.update_description(self._description)
        filter_input = self.query_one("#choice-filter", Input)
        filter_input.placeholder = self._placeholder or ""
        self._set_filter_visible(self._placeholder is not None)
        if self._placeholder is None:
            filter_value = ""
        with self.prevent(Input.Changed):
            filter_input.value = filter_value
        filter_input.cursor_position = len(filter_value)
        self._refresh_options(
            needle=filter_value, preferred_value=self._settings.get("initial_value")
        )
        self._show_hint(self._settings.get("interaction_hint"))
        self._focus_menu()

    def switch_page(
        self, *, navigation_id: MenuDestination, **page: Unpack[ChoicePageOptions]
    ) -> None:
        if not self._accepts_choice_updates() or self._navigation_id == navigation_id:
            return
        root = self._page_stack[0] if self._page_stack else self._page()
        retain_root = root.get("retain_for_switching", False)
        returning_to_root = retain_root and navigation_id == root["navigation_id"]
        self._page_stack = [root] if retain_root and not returning_to_root else []
        if returning_to_root:
            page["retain_for_switching"] = True
        self.replace_page(navigation_id=navigation_id, **page)

    def push_page(
        self, *, navigation_id: MenuDestination | None = None, **page: Unpack[ChoicePageOptions]
    ) -> None:
        if not self._accepts_choice_updates():
            return
        self._page_stack.append(self._page())
        self.replace_page(navigation_id=navigation_id, **page)

    def pop_page(
        self, *, choices: tuple[Choice, ...] | None = None, initial_value: str | None = None
    ) -> bool:
        if not self._page_stack:
            return False
        page = self._page_stack.pop()
        if choices is not None:
            page["choices"] = choices
        if initial_value is not None:
            page["initial_value"] = initial_value
            page["filter_value"] = ""
        self.replace_page(**page)
        return True

    async def pop_page_refreshed(self) -> bool:
        if not self._page_stack:
            return False
        page = self._page_stack[-1]
        revision = self.page_revision
        refresh = page.get("on_refresh")
        choices = await refresh() if refresh is not None else None
        if self._accepts_choice_updates() and revision == self.page_revision:
            self.pop_page(choices=choices)
        return True

    def update_parent_choices(
        self,
        choices: tuple[Choice, ...],
        *,
        initial_value: str | None = None,
        description: str | None = None,
    ) -> bool:
        if not self._page_stack:
            return False
        parent = self._page_stack[-1]
        parent["choices"] = choices
        if description is not None:
            parent["description"] = description
        if initial_value is not None:
            parent["initial_value"] = initial_value
        return True

    def update_choices(
        self,
        choices: tuple[Choice, ...],
        *,
        expected_revision: int | None = None,
        preferred_value: str | None = None,
        title: str | None = None,
    ) -> bool:
        if not self._accepts_choice_updates() or (
            expected_revision is not None and self.page_revision != expected_revision
        ):
            return False
        if title is not None and title != self._title:
            self._title = title
            self.query_one("#choice-title", Static).update(
                label_text(title, theme=theme_for(self)), layout=False
            )
        if preferred_value is None:
            preferred_value = self._selected_value()
        self._choices = choices
        self._refresh_options(
            needle=self.query_one("#choice-filter", Input).value, preferred_value=preferred_value
        )
        return True

    async def refresh_choices(self) -> bool:
        if not self._accepts_choice_updates() or self._on_refresh is None:
            return False
        page_revision = self.page_revision
        choices = await self._on_refresh()
        if choices is None or not self._accepts_choice_updates():
            return False
        return self.update_choices(
            choices, expected_revision=page_revision, preferred_value=self._selected_value()
        )

    def _accepts_choice_updates(self) -> bool:
        return self.is_mounted and self.is_attached and self.is_running and self.display

    async def prepare(self) -> None:
        if not self._choices and self._on_refresh is not None:
            self._choices = await self._on_refresh() or ()

    async def _prepare_child(self, screen: ModalScreen[ScreenResult]) -> bool:
        revision = self.page_revision
        if not self._accepts_choice_updates() or self.app.screen is not self:
            return False
        if isinstance(screen, ChoiceScreen):
            screen._is_child = True
            await screen.prepare()
        return (
            self._accepts_choice_updates()
            and self.app.screen is self
            and revision == self.page_revision
        )

    def _mark_selection(
        self, choices: tuple[Choice, ...], current: str | None
    ) -> tuple[Choice, ...]:
        if current is None:
            return choices
        marker = theme_for(self).selected_choice_marker
        return tuple(
            replace(choice, marker=marker) if choice.value == current else choice
            for choice in choices
        )

    def push_picker(
        self,
        title: str,
        choices: tuple[Choice, ...],
        *,
        current: str | None,
        save: Callable[[str], Awaitable[bool]],
        mark_current: bool = True,
        placeholder: str | None = None,
        on_refresh: ChoiceRefreshHandler | None = None,
    ) -> None:
        """Return to the updated parent only after a successful single selection."""

        async def select(value: str) -> None:
            revision = self.page_revision
            if await save(value) and self.page_revision == revision:
                await self.pop_page_refreshed()

        self.push_page(
            title=title,
            placeholder=placeholder,
            choices=self._mark_selection(choices, current) if mark_current else choices,
            initial_value=current,
            on_select=select,
            on_refresh=on_refresh,
        )

    async def pick(
        self,
        title: str,
        choices: tuple[Choice, ...],
        *,
        initial_value: str | None = None,
        placeholder: str | None = None,
    ) -> str | None:
        """Mark and focus the current value, restoring the parent filter on return."""
        return await self.open_child(
            ChoiceScreen(
                title=title,
                choices=self._mark_selection(choices, initial_value),
                placeholder=placeholder,
                initial_value=initial_value,
            )
        )

    async def open_child(self, screen: ModalScreen[ScreenResult]) -> ScreenResult | None:
        async def wait_for_child() -> ScreenResult | None:
            if await self._prepare_child(screen):
                self._hide_for_child()
                return await asyncio.shield(self.app.push_screen(screen, wait_for_dismiss=True))
            return None

        worker: Worker[ScreenResult | None] = self.app.run_worker(
            wait_for_child, group=f"choice-child-{id(self)}", exclusive=True
        )
        try:
            return await worker.wait()
        except WorkerCancelled as exc:
            raise asyncio.CancelledError from exc

    def show_child(self, screen: ModalScreen[ScreenResult]) -> None:
        async def push_child() -> None:
            if await self._prepare_child(screen):
                self._hide_for_child()
                await self.app.push_screen(screen)

        _worker: Worker[None] = self.app.run_worker(
            push_child, group=f"choice-child-{id(self)}", exclusive=True
        )

    def _page(self) -> _SavedPage:
        result = _SavedPage(
            **self._settings,
            navigation_id=self._navigation_id,
            filter_value=self.query_one("#choice-filter", Input).value,
        )
        result["title"] = self._title
        result["description"] = self._description
        result["choices"] = self._choices
        result["initial_value"] = self._selected_value()
        return result

    def _selected_value(self) -> str | None:
        i = self._list.highlighted
        return self._list.get_option_at_index(i).id if i is not None else None

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.display:
            self._refresh_options(needle=event.value, preferred_value=None)

    def _refresh_options(
        self, *, needle: str, preferred_value: str | None, preferred_position: int | None = None
    ) -> None:
        theme = theme_for(self)
        self._list.show_rows(
            self._choices, needle, theme, self.progress, preferred_value, preferred_position
        )
        self.progress.sync(theme)
        self._render_hint()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id is None:
            return
        event.stop()
        selected = str(event.option.id)
        if (self.page_revision, selected) in self._pending_selections:
            return
        _worker: Worker[None] = self.app.run_worker(
            partial(self._run_choice, selected),
            group=f"choice-selection-{id(self)}",
            exclusive=True,
        )

    async def _run_choice(self, selected: str) -> None:
        request = (self.page_revision, selected)
        self._pending_selections.add(request)
        try:
            await self._select_choice(selected)
        except WorkerCancelled as exc:
            raise asyncio.CancelledError from exc
        finally:
            self._pending_selections.discard(request)

    async def _select_choice(self, selected: str) -> None:
        if not self._accepts_choice_updates():
            return

        select = self._settings.get("on_select")
        if select is None:
            self.dismiss(cast(ScreenResultT, selected))
            return
        revision = self.page_revision
        choices = await select(selected)
        if revision != self.page_revision or not self._accepts_choice_updates():
            return
        if choices is None and self.navigation_id is None and self._on_refresh:
            choices = await self._on_refresh()
        if (
            choices is None
            or choices is self._choices
            or revision != self.page_revision
            or not self._accepts_choice_updates()
        ):
            return
        retain = self._settings.get("retain_focus_position_on_select", False)
        self._choices = choices
        self._refresh_options(
            needle=self.query_one(Input).value,
            preferred_value=None if retain else self._selected_value(),
            preferred_position=self._list.position() if retain else None,
        )

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if self._on_highlight is None or event.option.id is None:
            return
        if self._highlight_callback_pending:
            return
        self._highlight_callback_pending = True
        if not self.call_after_refresh(self._sync_highlight_callback):
            self._highlight_callback_pending = False

    def _sync_highlight_callback(self) -> None:
        self._highlight_callback_pending = False
        if not self._accepts_choice_updates() or self._on_highlight is None:
            return
        selected = self._selected_value()
        if selected is not None:
            self._on_highlight(selected)

    async def action_cancel(self) -> None:
        if (cancel := self._settings.get("on_cancel")) and cancel():
            return
        if self.pop_page():
            if self._on_refresh is not None:
                _worker: Worker[bool] = self.run_worker(
                    self.refresh_choices, group="choice-return", exclusive=True
                )
            return
        self.dismiss(None)

    def action_previous_choice(self) -> None:
        self._list.move(-1)

    def action_next_choice(self) -> None:
        self._list.move(1)

    def action_previous_group(self) -> None:
        self._move_group(-1)

    def action_next_group(self) -> None:
        self._move_group(1)

    def _move_group(self, direction: int) -> None:
        if self._on_adjust is None:
            self._list.move(direction, group=True)
        elif (key := self._selected_value()) is not None:
            choices = self._on_adjust(key, direction)
            if choices is not None and choices is not self._choices:
                self.update_choices(choices, preferred_value=key)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "switch_domain":
            return self._on_tab is not None
        if action in {"previous_group", "next_group"}:
            return self._on_adjust is not None or self._list.grouped
        return super().check_action(action, parameters)

    def action_accept_choice(self) -> None:
        self._list.action_select()

    async def action_switch_domain(self) -> None:
        if self._on_tab is not None:
            self.run_worker(self._on_tab(), group="choice-domain", exclusive=True)

    def refresh_theme(self) -> None:
        title = self.query_one("#choice-title", Static)
        title.update(label_text(cast(Text, title.content).plain, theme=theme_for(self)))
        self.progress.stop()
        self._refresh_options(
            needle=self.query_one(Input).value, preferred_value=self._selected_value()
        )
        self._show_hint()


def loading_menu(app: App, value: str | None = None) -> AbstractContextManager[None]:
    screen = app.screen
    return screen.loading_choice(value) if isinstance(screen, ChoiceScreen) else nullcontext()


def open_navigation_menu(
    show: Callable[[ChoiceScreen], object],
    menu: ChoiceScreen | None,
    *,
    switch: bool,
    navigation_id: MenuDestination,
    **page: Unpack[ChoicePageOptions],
) -> ChoiceScreen:
    """Show a keyboard destination on a new screen or the current navigation stack."""
    if menu is None:
        menu = ChoiceScreen(navigation_id=navigation_id, **page)
        show(menu)
    elif switch:
        menu.switch_page(navigation_id=navigation_id, **page)
    else:
        menu.push_page(navigation_id=navigation_id, **page)
    return menu

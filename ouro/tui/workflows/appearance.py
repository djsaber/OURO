import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from typing import Protocol
from weakref import ReferenceType, ref

from textual.worker import Worker

from ouro.kernel.errors import OuroError
from ouro.tui.runtime.state import DisplayState, LatestRunner
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, THEME_SATURATION_LEVELS, TUI_THEMES, TuiTheme
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.context import WorkflowContext
from ouro.tui.workflows.sessions import _SESSION_GROUPING_LABELS

_WELCOME_PACKAGE_PREFIX = "welcome-package:"


_WELCOME_STYLE_PREFIX = "welcome:"


class StyleOption(Protocol):
    @property
    def style_id(self) -> str: ...
    @property
    def label(self) -> str: ...
    @property
    def description(self) -> str: ...


class StylePackage(Protocol):
    @property
    def package_id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def author(self) -> str: ...
    @property
    def themes(self) -> tuple[StyleOption, ...]: ...


class ThemeSurface(Protocol):
    @property
    def welcome_style(self) -> StyleOption: ...
    def welcome_style_unavailable_reason(self, identity: str) -> str | None: ...
    async def check_styles(self) -> None: ...
    async def apply_style(self) -> None: ...
    def apply_tui_theme(self, theme: TuiTheme, source: TuiTheme, saturation_level: int) -> None: ...
    async def wait_for_theme_render_or_request(self, changed: asyncio.Event) -> None: ...


@dataclass(eq=False, repr=False)
class ThemeMenu:
    nav: WorkflowContext
    display: DisplayState
    basic: StyleOption
    packages: tuple[StylePackage, ...]
    surface: ThemeSurface
    changed: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    picker: ReferenceType[ChoiceScreen] | None = field(default=None, init=False)
    runner: LatestRunner[None] = field(init=False)

    def __post_init__(self) -> None:
        self.runner = LatestRunner(self.switch_tui_themes)

    async def choose_theme(self, *, menu: ChoiceScreen | None = None) -> None:
        with self.nav.loading(None):
            await self.surface.check_styles()
        selected_theme_id = self.display.pending_theme or self.nav.theme().theme_id
        selected_level = self.theme_choice_saturation_level(selected_theme_id)
        selected_style = self.surface.welcome_style.style_id
        initial_choice = next(
            (
                f"{_WELCOME_PACKAGE_PREFIX}{package.package_id}"
                for package in self.packages
                if any(style.style_id == selected_style for style in package.themes)
            ),
            f"{_WELCOME_STYLE_PREFIX}{selected_style}",
        )
        theme_screen: ChoiceScreen

        def theme_choices() -> tuple[Choice, ...]:
            return self.theme_choices(
                selected_theme_id=selected_theme_id,
                selected_level=selected_level,
            )

        async def refresh_themes() -> tuple[Choice, ...]:
            return theme_choices()

        async def select_choice(value: str) -> tuple[Choice, ...] | None:
            nonlocal selected_theme_id, selected_level
            if value.startswith(_WELCOME_PACKAGE_PREFIX):
                package = next(
                    package
                    for package in self.packages
                    if package.package_id == value.removeprefix(_WELCOME_PACKAGE_PREFIX)
                )
                self.choose_welcome_package(package, menu=theme_screen)
                return None
            if value.startswith(_WELCOME_STYLE_PREFIX):
                worker: Worker[bool] = self.nav.start(
                    partial(self.set_welcome_style, value.removeprefix(_WELCOME_STYLE_PREFIX)),
                    group="welcome-style",
                )
                saved = await asyncio.shield(worker.wait())
                return theme_choices() if saved else None
            theme_id = value
            if theme_id != selected_theme_id:
                selected_theme_id = theme_id
            self.request_tui_theme(
                theme_id,
                saturation_level=selected_level,
            )
            return theme_choices()

        def preview_theme(screen: ChoiceScreen, theme_id: str) -> None:
            nonlocal selected_theme_id, selected_level
            theme = TUI_THEMES.get(theme_id)
            if theme is not None:
                if theme_id != selected_theme_id:
                    selected_theme_id = theme_id
                    screen.update_choices(
                        theme_choices(),
                        preferred_value=theme_id,
                    )
                screen.preview_accent(theme.accent_saturation_scale()[selected_level])
            else:
                screen.clear_accent_preview()

        def adjust_theme(
            screen: ChoiceScreen,
            theme_id: str,
            direction: int,
        ) -> tuple[Choice, ...] | None:
            nonlocal selected_theme_id, selected_level
            theme = TUI_THEMES.get(theme_id)
            if theme is None:
                return None
            if theme_id != selected_theme_id:
                selected_theme_id = theme_id
            level = max(0, min(THEME_SATURATION_LEVELS - 1, selected_level + direction))
            if level == selected_level:
                return None
            selected_level = level
            screen.preview_accent(theme.accent_saturation_scale()[level])
            return theme_choices()

        if menu is not None:
            theme_screen = menu
            menu.push_page(
                title="THEME",
                placeholder="Filter packages and colors…",
                choices=theme_choices(),
                initial_value=initial_choice,
                on_highlight=lambda theme_id: preview_theme(menu, theme_id),
                on_select=select_choice,
                on_refresh=refresh_themes,
                on_adjust=lambda theme_id, direction: adjust_theme(
                    menu,
                    theme_id,
                    direction,
                ),
                interaction_hint=DEFAULT_TUI_THEME.inline_separator.join(
                    ("↑/↓ move", "←/→ saturation", "Enter open/select", "Esc back")
                ),
            )
            self.picker = ref(menu)
            return

        def preview_standalone_theme(theme_id: str) -> None:
            preview_theme(theme_screen, theme_id)

        theme_screen = ChoiceScreen(
            title="THEME",
            placeholder="Filter packages and colors…",
            choices=theme_choices(),
            initial_value=initial_choice,
            on_highlight=preview_standalone_theme,
            on_select=select_choice,
            on_refresh=refresh_themes,
            on_adjust=lambda theme_id, direction: adjust_theme(
                theme_screen,
                theme_id,
                direction,
            ),
            interaction_hint=DEFAULT_TUI_THEME.inline_separator.join(
                ("↑/↓ move", "←/→ saturation", "Enter open/select", "Esc close")
            ),
        )
        self.picker = ref(theme_screen)
        await self.nav.choose(theme_screen)

    def choose_welcome_package(self, package: StylePackage, *, menu: ChoiceScreen) -> None:
        def choices() -> tuple[Choice, ...]:
            selected = self.surface.welcome_style.style_id
            return tuple(
                Choice(
                    f"{_WELCOME_STYLE_PREFIX}{style.style_id}",
                    style.label,
                    description=style.description,
                    marker=(
                        self.nav.theme().selected_choice_marker
                        if style.style_id == selected
                        else ""
                    ),
                )
                for style in package.themes
                if self.surface.welcome_style_unavailable_reason(style.style_id) is None
            )

        async def refresh() -> tuple[Choice, ...]:
            return choices()

        async def select(value: str) -> tuple[Choice, ...] | None:
            worker: Worker[bool] = self.nav.start(
                partial(self.set_welcome_style, value.removeprefix(_WELCOME_STYLE_PREFIX)),
                group="welcome-style",
            )
            if not await asyncio.shield(worker.wait()):
                return None
            return choices()

        menu.push_page(
            title=package.name.upper(),
            description=f"{package.description}\nBy {package.author}",
            placeholder="Filter themes…",
            choices=choices(),
            initial_value=f"{_WELCOME_STYLE_PREFIX}{self.surface.welcome_style.style_id}",
            on_select=select,
            on_refresh=refresh,
            interaction_hint=DEFAULT_TUI_THEME.inline_separator.join(
                ("↑/↓ move", "Enter select", "Esc back")
            ),
        )

    async def set_welcome_style(self, value: str) -> bool:
        if reason := self.surface.welcome_style_unavailable_reason(value):
            self.nav.notify(reason, severity="warning", markup=False)
            return False
        try:
            await self.display.update_preferences(welcome_style=value, skip_unchanged=False)
        except OuroError as exc:
            self.nav.notify_error(exc, title="Could not save the welcome style")
            return False
        await self.surface.apply_style()
        await self.refresh_theme_picker()
        return True

    def theme_choices(
        self,
        *,
        selected_theme_id: str | None = None,
        selected_level: int | None = None,
    ) -> tuple[Choice, ...]:
        if selected_theme_id is None:
            selected_theme_id = self.display.pending_theme or self.nav.theme().theme_id
        if selected_level is None:
            selected_level = (
                self.display.pending_saturation
                if self.display.pending_saturation is not None
                else self.display.saturation
            )

        def theme_choice(theme: TuiTheme) -> Choice:
            saturation_scale = theme.accent_saturation_scale()
            is_selected = theme.theme_id == selected_theme_id
            display_level = selected_level if is_selected else 0
            display_accent = saturation_scale[display_level]
            return Choice(
                theme.theme_id,
                theme.label,
                group="Theme color",
                leading_swatch=display_accent,
                swatches=saturation_scale,
                swatch_marker_index=selected_level if is_selected else None,
                trailing_accent=display_accent,
                loading=theme.theme_id == self.display.pending_theme,
            )

        selected_style = self.surface.welcome_style.style_id
        basic = self.basic
        welcome_choices = [
            Choice(
                f"{_WELCOME_STYLE_PREFIX}{basic.style_id}",
                basic.label,
                group="Welcome style",
                marker=(
                    self.nav.theme().selected_choice_marker
                    if selected_style == basic.style_id
                    else ""
                ),
            )
        ]
        for package in self.packages:
            available = tuple(
                style
                for style in package.themes
                if self.surface.welcome_style_unavailable_reason(style.style_id) is None
            )
            if not available:
                continue
            active = next((style for style in available if style.style_id == selected_style), None)
            count = len(available)
            welcome_choices.append(
                Choice(
                    f"{_WELCOME_PACKAGE_PREFIX}{package.package_id}",
                    package.name,
                    group="Welcome style",
                    trailing=active.label
                    if active
                    else f"{count} theme{'s' if count != 1 else ''}",
                    marker=self.nav.theme().selected_choice_marker if active else "",
                )
            )
        return (*welcome_choices, *(theme_choice(theme) for theme in TUI_THEMES.values()))

    def theme_choice_saturation_level(self, theme_id: str) -> int:
        """Return the persisted or pending level used to initialize the picker."""

        if self.display.pending_theme is not None:
            if theme_id == self.display.pending_theme:
                return self.display.pending_saturation or 0
            return 0
        if theme_id == self.nav.theme().theme_id:
            return self.display.saturation
        return 0

    async def refresh_theme_picker(self) -> None:
        screen = self.picker() if self.picker is not None else None
        if screen is not None:
            await screen.refresh_choices()

    def request_tui_theme(
        self,
        theme_id: str,
        *,
        saturation_level: int | None = None,
    ) -> None:
        theme = TUI_THEMES.get(theme_id)
        if theme is None:
            self.nav.notify(
                f"Theme {theme_id} is unavailable. Choose another theme.",
                severity="error",
                markup=False,
            )
            return
        level = (
            self.display.preferences.theme_saturation_level
            if saturation_level is None
            else saturation_level
        )
        try:
            theme.saturation_for_level(level)
        except ValueError:
            self.nav.notify(
                "Choose a saturation level offered for this theme.", severity="error", markup=False
            )
            return
        if theme_id == self.display.pending_theme and level == self.display.pending_saturation:
            return
        if (
            self.display.pending_theme is None
            and theme_id == self.nav.theme().theme_id
            and level == self.display.saturation
            and self.display.preferences.theme == theme_id
            and self.display.preferences.theme_saturation_level == level
        ):
            return

        self.display.pending_theme = theme_id
        self.display.pending_saturation = level
        self.changed.set()
        busy = self.runner.running
        self.runner.request()
        if not busy:
            _worker: Worker[None] = self.nav.start(
                self.runner.wait,
                name="tui-theme-switch",
                group="theme-switch",
            )

    async def switch_tui_themes(self) -> None:
        """Persist and render only the latest requested complete theme."""

        revision = self.runner.revision
        theme_id = self.display.pending_theme
        saturation_level = self.display.pending_saturation
        if saturation_level is None or theme_id is None:
            return
        source_theme = TUI_THEMES[theme_id]
        theme = source_theme.at_saturation_level(saturation_level)
        self.changed.clear()
        try:
            if not await self.display.update_preferences(
                theme=theme_id,
                theme_saturation_level=saturation_level,
                current=lambda: revision == self.runner.revision,
                skip_unchanged=False,
            ):
                return
        except OuroError as exc:
            if revision != self.runner.revision:
                return
            self.display.pending_theme = None
            self.display.pending_saturation = None
            self.nav.notify_error(exc, title="Could not save the theme")
            await self.refresh_theme_picker()
            return

        self.surface.apply_tui_theme(theme, source_theme, saturation_level)
        await self.surface.wait_for_theme_render_or_request(self.changed)
        if revision != self.runner.revision:
            return

        self.display.pending_theme = None
        self.display.pending_saturation = None
        await self.refresh_theme_picker()


@dataclass(eq=False, repr=False)
class DisplayMenu:
    nav: WorkflowContext
    display: DisplayState
    set_harness: Callable[[bool], Coroutine[None, None, bool]]
    set_reasoning: Callable[[str], Coroutine[None, None, bool]]
    set_collapse: Callable[[bool], Coroutine[None, None, bool]]

    async def choose_display(self, *, menu: ChoiceScreen) -> None:
        def choices() -> tuple[Choice, ...]:
            return tuple(
                Choice(value, label, enabled_state=shown)
                for value, label, shown in (
                    ("thinking", "Thinking", self.display.preferences.reasoning_expanded),
                    ("harness", "Harness messages", self.display.preferences.show_harness_messages),
                    ("traces", "Execution traces", not self.display.preferences.collapse_traces),
                )
            )

        async def select(value: str) -> tuple[Choice, ...] | None:
            if value == "thinking":
                apply = partial(
                    self.set_reasoning,
                    "collapse" if self.display.preferences.reasoning_expanded else "expand",
                )
            elif value == "harness":
                apply = partial(
                    self.set_harness, not self.display.preferences.show_harness_messages
                )
            elif value == "traces":
                apply = partial(self.set_collapse, not self.display.preferences.collapse_traces)
            else:
                return None
            worker: Worker[bool] = self.nav.start(apply, group="display-preference")
            if not await asyncio.shield(worker.wait()):
                return None
            return choices()

        menu.push_page(
            title="DISPLAY",
            placeholder=None,
            choices=choices(),
            on_select=select,
        )

    async def choose_session_grouping(self, *, menu: ChoiceScreen) -> None:
        def grouping_choices() -> tuple[Choice, ...]:
            return tuple(
                Choice(
                    value,
                    label,
                    marker=(
                        self.nav.theme().selected_choice_marker
                        if value == self.display.preferences.session_grouping
                        else ""
                    ),
                )
                for value, label in _SESSION_GROUPING_LABELS.items()
            )

        async def select_grouping(value: str) -> tuple[Choice, ...] | None:
            try:
                await self.display.update_preferences(session_grouping=value, skip_unchanged=False)
            except OuroError as exc:
                self.nav.notify_error(
                    exc, title="Could not save the conversation grouping", severity="warning"
                )
                return None
            return grouping_choices()

        menu.push_page(
            title="SESSION GROUPING",
            placeholder=None,
            choices=grouping_choices(),
            initial_value=self.display.preferences.session_grouping,
            on_select=select_grouping,
        )

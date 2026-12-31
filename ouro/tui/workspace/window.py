import asyncio
import logging
from collections.abc import Callable, Coroutine, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from textual.app import App
from textual.binding import Binding
from textual.containers import Vertical
from textual.worker import Worker

from ouro.config.models import AvailableModel, ModelReasoningState
from ouro.kernel.cancellation import run_blocking
from ouro.kernel.errors import ConfigError, OuroError
from ouro.kernel.reasoning import REASONING_EFFORTS
from ouro.tui.runtime.client import (
    HostClient,
    project_mcp_system_status,
    project_usage_system_status,
)
from ouro.tui.runtime.models import (
    LoadedSession,
    QueuedInput,
    RuntimeActivitySnapshot,
    SessionApprovalMode,
    SessionHistoryAnchor,
    TuiSessionControlStatus,
    TuiSystemStatus,
)
from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
from ouro.tui.runtime.state import (
    DisplayState,
    HistoryState,
    LatestRunner,
    StatusState,
    WindowState,
)
from ouro.tui.runtime.status import model_display_label
from ouro.tui.runtime.stream import subagent_task_status
from ouro.tui.terminal.theme import TUI_THEMES, TuiTheme
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import BrandHeader
from ouro.tui.workflows.model_choices import (
    UNAVAILABLE_MODEL_LABEL,
    status_model_label,
)
from ouro.tui.workspace.composer.attachment_picker import AttachmentPicker
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandChoices
from ouro.tui.workspace.composer.session_picker import SessionPicker
from ouro.tui.workspace.composer.skill_picker import SkillPicker
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.conversation.buffer import HistoryBuffer, TranscriptState
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.welcome import (
    DEFAULT_WELCOME_STYLE,
    ThemePackage,
    WelcomeRequirements,
    WelcomeStyle,
    welcome_catalog,
)
from ouro.tui.workspace.welcome.packages import load_theme_packages

type SessionStatus = tuple[
    ModelReasoningState | None, tuple[TuiSessionControlStatus, ...], SessionApprovalMode, bool
]


_THOUGHT_DISPLAY_OPTIONS: dict[str, bool] = {"expand": True, "collapse": False}


@dataclass(frozen=True, slots=True)
class CachedSessionHistory:
    state: HistoryBuffer | None
    anchor: SessionHistoryAnchor | None
    show_harness_messages: bool
    run_ids: frozenset[str]
    next_before_seq: int | None
    scroll_y: float | None


@dataclass(eq=False, repr=False)
class Window:
    app: App[int]
    client: HostClient
    state: WindowState[CachedSessionHistory]
    theme: TuiTheme
    packages: tuple[ThemePackage, ...]
    package_error: str | None
    preferences_error: str | None = field(default=None, init=False)
    reference_picker: AttachmentPicker | SkillPicker | SessionPicker | None = field(
        default=None, init=False
    )
    surface: WelcomePanel = field(init=False)
    choices: CommandChoices = field(default_factory=CommandChoices, init=False)
    main: Vertical = field(init=False)
    header: BrandHeader = field(init=False)
    conversation: ConversationView = field(init=False)
    transcript: TranscriptState = field(default_factory=TranscriptState, init=False)
    styles: Mapping[str, WelcomeStyle] = field(init=False)
    requirements: WelcomeRequirements = field(default_factory=WelcomeRequirements, init=False)
    full_refresh: bool = field(default=False, init=False)
    welcome_runner: LatestRunner[None] = field(init=False)
    status_runner: LatestRunner[SessionStatus | None] = field(init=False)

    def __post_init__(self) -> None:
        self.styles = welcome_catalog(self.packages)
        self.status_runner = LatestRunner(self.read_session_status, self.apply_session_status)
        self.welcome_runner = LatestRunner(self.read_welcome)

    def start(
        self,
        work: Callable[[], Coroutine[None, None, None]],
        *,
        group: str,
        exclusive: bool = False,
    ) -> Worker[None]:
        return self.app.run_worker(work, group=group, exclusive=exclusive)

    def forget_history(self, session_id: str) -> None:
        self.state.history.sessions.pop(session_id, None)

    def set_title(self, title: str) -> None:
        self.header.set_context(session_title=title)

    def surface_available(self) -> bool:
        return not self.state.closing and hasattr(self, "surface") and self.surface.is_mounted

    def notify_error(
        self, title: str, error: Exception, *, severity: Literal["error", "warning"] = "error"
    ) -> None:
        self.app.notify(str(error), title=title, severity=severity, markup=False)

    def sync_session_navigation_panel(self, visible_session_id: str | None = None) -> None:
        session = self.state.session
        if not self.surface_available():
            return
        panel = self.surface.navigation
        panel.set_nodes(
            main_session_id=session.root_id,
            subagents=session.nodes.values(),
            main_status=session.root_status,
            side_sessions=session.side_sessions,
        )
        panel.display = bool(session.nodes or session.side_sessions) or not self.transcript.welcome
        visible_session_id = visible_session_id or session.visible_id
        if visible_session_id is not None:
            panel.set_current_session(visible_session_id)

    @property
    def activity_override(self) -> str | None:
        state = self.state.session
        return (
            state.operation[1] if state.operation and state.operation[0] == state.revision else None
        )

    def close_attachment_menu(self) -> None:
        self.reference_picker = None
        composer = self.surface.composer
        if composer.attachment_menu_open:
            composer.finish_attachment_menu()
            self.surface.command_popup.hide()

    def owns_session_surface(self, session_id: str) -> bool:
        if not self.state.session.allows("configure"):
            return False
        if self.state.session.projection is not None:
            return self.state.session.projection.session_id == session_id
        return self.state.session.session_id == session_id

    def sync_composer_placeholder(self) -> None:
        """Project run and interaction state onto the composer hint."""

        if not self.surface_available():
            return
        if not self.state.session.allows("configure"):
            composer = self.surface.composer
            composer.set_subagent_placeholder()
            return
        interaction = self.state.interaction.pending
        if interaction is not None and interaction.kind == "question":
            placeholder = {
                "feedback": Composer.REVIEW_FEEDBACK_PLACEHOLDER,
                "freeform": Composer.FREEFORM_PLACEHOLDER,
                None: Composer.QUESTION_PLACEHOLDER,
            }[self.state.interaction.reply]
        elif self.has_active_run():
            composer = self.surface.composer
            composer.set_active_run_placeholder()
            return
        else:
            placeholder = Composer.DEFAULT_PLACEHOLDER
        self.surface.composer.set_plain_placeholder(placeholder)

    def visible_history(self) -> tuple[str, int, int] | None:
        observation = self.state.session.observation
        projection = self.state.session.projection
        if observation is None or projection is None:
            return None
        return (
            projection.session_id,
            projection.history_epoch,
            projection.message_sequence,
        )

    def active_navigation_menu(self) -> ChoiceScreen | None:
        """Return the active reusable menu surface, excluding transient dialogs."""

        screen = self.app.screen
        return (
            screen
            if isinstance(screen, ChoiceScreen) and screen.navigation_root_id is not None
            else None
        )

    def has_active_run(self) -> bool:
        return (
            self.state.session.projection is not None
            and self.state.session.projection.activity.status
            in {
                "queued",
                "running",
                "cancelling",
                "waiting_user",
                "waiting_approval",
                "waiting_child",
            }
        )

    def apply_reasoning_state(self, state: ModelReasoningState) -> None:
        """Project the effective thinking level onto the status line.

        The label appears only when reasoning is effectively on. An enabled
        intent without an effort is shown as ``thinking``; ``disabled`` and
        unresolved ``default`` intents hide the indicator so the status line
        falls back to the model endpoint alone.
        """
        if not self.surface_available():
            return
        self.state.status.reasoning = state
        status_line = self.surface.status_line
        status_line.indicator.set_model(status_model_label(state.model))
        status_line.set_context_budget(state.model.context_budget.input_tokens)
        if state.capability.activation == "unsupported" or state.effective.mode != "enabled":
            value, peak = None, False
        else:
            value = state.effective.effort or "thinking"
            peak = _reasoning_peak(state)
        self.surface.status_line.indicator.set_reasoning(value, peak=peak)

    async def refresh_reasoning_indicator(self) -> None:
        """Resolve configuration off the UI loop and apply only to its owning view."""
        read = self.status_runner.revision
        revision = self.state.session.revision
        session_id = self.state.session.session_id
        try:
            state = await self.client.session_reasoning()
        except ConfigError:
            state = None
        if (
            not self.surface_available()
            or revision != self.state.session.revision
            or session_id != self.state.session.session_id
            or self.status_runner.revision != read
        ):
            return
        self.show_reasoning(state)

    def show_reasoning(self, state: ModelReasoningState | None) -> None:
        if state is None:
            self.state.status.reasoning = None
            status_line = self.surface.status_line
            status_line.indicator.set_reasoning(None)
            status_line.set_context_budget(None)
        else:
            self.apply_reasoning_state(state)

    def configuration_status_changed(self) -> None:
        if self.state.closing:
            return
        self.schedule_session_status_refresh()
        self.start_welcome_status_refresh()

    async def read_session_status(self) -> SessionStatus | None:
        """Project current configuration without reloading conversation history."""
        if self.state.closing or not self.state.session.allows("configure"):
            return None
        revision = self.state.session.revision
        session_id = self.state.session.session_id
        try:
            result = await self.client.session_status()
        except Exception:  # noqa: BLE001 - isolate a failed status read from execution.
            logging.getLogger(__name__).exception("Could not refresh session status")
            return None
        if (
            not self.surface_available()
            or not self.state.session.allows("configure")
            or self.state.session.revision != revision
            or session_id != self.state.session.session_id
        ):
            return None
        return result

    def apply_approval_status(self, mode: SessionApprovalMode, *, unattended: bool) -> None:
        if self.state.session.allows("configure"):
            self.state.session.approval_mode = mode
            self.state.session.unattended = unattended
        self.surface.status_line.indicator.set_approval_mode(
            mode, unattended=unattended, interactive=self.state.session.allows("configure")
        )

    def apply_session_status(self, result: SessionStatus | None) -> None:
        if result is None or not self.state.session.allows("configure"):
            return
        state, statuses, approval, unattended = result
        status_line = self.surface.status_line
        status_line.indicator.set_subagent(None)
        self.show_reasoning(state)
        self.apply_approval_status(approval, unattended=unattended)
        status_line.indicator.set_session_controls(tuple(status.label for status in statuses))

    def schedule_session_status_refresh(self) -> None:
        if not self.state.closing and self.state.session.allows("configure"):
            self.status_runner.request()

    def set_queue(self, inputs: tuple[QueuedInput, ...], *, waiting: bool = False) -> None:
        state = self.state.interaction
        state.queued_inputs = inputs
        state.waiting = waiting
        self.surface.queue.render_inputs()

    def sync_activity(self, activity: RuntimeActivitySnapshot) -> None:
        status_line = self.surface.status_line
        if override := self.activity_override:
            status_line.indicator.set_activity(override)
        else:
            queue = self.state.interaction
            preparing_input = bool(queue.queued_inputs) and not queue.waiting
            status_line.indicator.set_activity(
                "queued" if preparing_input else activity.activity,
                model_attempt=activity.model_attempt,
                model_max_attempts=activity.model_max_attempts,
            )
        request = activity.context_status
        metrics = activity.effective_context_metrics or (request.metrics if request else None)
        status_line.set_context(
            metrics.estimated_input_tokens if metrics else None,
            budget=metrics.input_budget_tokens if metrics else None,
            session=request.session_id if request else None,
            epoch=activity.history_epoch,
            total=request.provider_reported_input_tokens if request else None,
            cached=request.provider_reported_cache_read_tokens if request else None,
            pending=request is not None
            and request.completed_at is None
            and request.interrupted_at is None,
        )
        self.sync_composer_placeholder()

    async def refresh_approval_indicator(self) -> None:
        try:
            mode, unattended = await self.client.session_approval()
        except Exception:  # noqa: BLE001 - status projection must not block the Host.
            return
        self.apply_approval_status(mode, unattended=unattended)

    def start_welcome_status_refresh(self) -> None:
        if not self.welcome_status_visible():
            return
        busy = self.welcome_runner.running
        self.full_refresh = True
        self.welcome_runner.request()
        if not busy:
            self.start(self.welcome_runner.wait, group="welcome-status")

    def apply_welcome_mode(self, enabled: bool) -> None:
        self.header.display = not enabled
        self.transcript.welcome = enabled
        self.main.set_class(enabled, "welcome-page")
        self.surface.set_welcome_mode(enabled)
        self.sync_session_navigation_panel()

    def render_welcome(self) -> None:
        self.surface.set_system_status(
            replace(self.state.status.system, workspace=self.state.session.workspace)
        )

    async def watch_mcp_status(self) -> None:
        async with aclosing(self.client.stream.mcp_changes()) as changes:
            async for _ in changes:
                if self.state.closing:
                    return
                self.sync_mcp_status()

    def sync_mcp_status(self) -> None:
        """Refresh the visible summary from the process-owned live MCP records."""

        if self.state.closing:
            return
        status = project_mcp_system_status(
            self.state.status.system,
            self.client.sessions.mcp_servers(),
        )
        if status == self.state.status.system:
            return
        self.state.status.system = status
        self.render_welcome()

    async def refresh_welcome_status(self) -> None:
        if not self.welcome_status_visible():
            return
        busy = self.welcome_runner.running
        task = self.welcome_runner.request()
        if not busy and task is not None:
            await task

    async def read_welcome(self) -> None:
        if not self.welcome_status_visible():
            return
        requested = "system" if self.full_refresh else "usage"
        self.full_refresh = False
        revision = self.state.session.revision
        previous = self.state.status.system
        try:
            if requested == "system":
                status = await self.client.system_status()
            else:
                usage = await self.client.sessions.usage_summary()
                status = project_usage_system_status(self.state.status.system, usage)
        except Exception as exc:  # noqa: BLE001 - retain the last valid Host projection.
            if self.welcome_status_visible() and revision == self.state.session.revision:
                self.app.notify(
                    f"Could not refresh {requested} status: {exc}",
                    severity="warning",
                    markup=False,
                )
            return
        if not self.welcome_status_visible():
            return
        if revision != self.state.session.revision:
            return
        if requested == "system" and previous != self.state.status.system:
            self.full_refresh = True
            self.welcome_runner.request()
            return
        if status != self.state.status.system:
            self.state.status.system = status
            self.render_welcome()

    def welcome_status_visible(self) -> bool:
        return self.surface_available() and bool(self.transcript.welcome)

    async def refresh_models(self) -> tuple[AvailableModel, ...]:
        """Synchronize the Host's model projection with the live Runtime catalog."""

        status = self.state.status
        models = await self.client.config.models()
        status.models = models
        status.system = replace(
            status.system,
            model_names=tuple(
                sorted(
                    (model_display_label(model) for model in models),
                    key=str.casefold,
                )
            ),
            model_count=len(models),
        )
        if self.surface_available():
            self.render_welcome()
        return models

    async def sync_task_status(self) -> None:
        status = self.state.status
        if not self.surface_available():
            return
        async with status.task_lock:
            counts, error = await self.client.sessions.task_status()
            if self.state.closing:
                return
            if counts != status.system.task_counts or error != status.system.task_error:
                status.system = replace(status.system, task_counts=counts, task_error=error)
                self.render_welcome()

    async def check_styles(self) -> None:
        await run_blocking(self.requirements.check_all, self.styles.values())

    async def apply_style(self) -> None:
        await self.surface.set_welcome_style(self.welcome_style)

    @property
    def welcome_style(self) -> WelcomeStyle:
        identity = self.state.display.preferences.welcome_style
        if self.welcome_style_unavailable_reason(identity):
            identity = DEFAULT_WELCOME_STYLE
        return self.styles[identity]

    def welcome_style_unavailable_reason(self, identity: str) -> str | None:
        if identity not in self.styles:
            detail = self.package_error or "Install or register its welcome style package."
            return f"Unknown welcome style {identity!r}. {detail}"
        return self.requirements.reason(self.styles[identity])

    async def set_collapse_traces(self, collapsed: bool) -> bool:
        try:
            if not await self.state.display.update_preferences(collapse_traces=collapsed):
                return True
        except OuroError as exc:
            self.notify_error("Could not save display preferences", exc)
            return False
        await self.conversation.set_collapse_traces(collapsed)
        return True

    async def wait_for_theme_render_or_request(self, changed: asyncio.Event) -> None:
        if not self.surface_available():
            return
        render_task = asyncio.create_task(self.conversation.wait_for_theme_refresh())
        request_task = asyncio.create_task(changed.wait())
        tasks = (render_task, request_task)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if render_task in done:
                await render_task
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def set_reasoning_expanded(self, value: str) -> bool:
        expanded = _THOUGHT_DISPLAY_OPTIONS.get(value)
        if expanded is None:
            return False
        try:
            await self.state.display.update_preferences(
                reasoning_expanded=expanded, skip_unchanged=False
            )
        except OuroError as exc:
            self.notify_error("Could not save display preferences", exc)
            return False
        await self.conversation.set_reasoning_expanded(expanded)
        return True

    def apply_tui_theme(
        self,
        theme: TuiTheme,
        source: TuiTheme | None = None,
        saturation_level: int | None = None,
    ) -> None:
        source_theme = theme if source is None else source
        self.state.display.saturation = (
            source_theme.saturation_level() if saturation_level is None else saturation_level
        )
        if theme == self.theme:
            return
        self.theme = theme
        self.app.console.pop_theme()
        self.app.console.push_theme(theme.rich_theme())
        self.app.refresh_css(animate=False)
        self.refresh_theme_content()

    def refresh_theme_content(self) -> None:
        for screen in self.app.screen_stack:
            for node in (screen, *screen.walk_children()):
                refresh_theme = getattr(node, "refresh_theme", None)
                if callable(refresh_theme):
                    refresh_theme()

    def show_session_status(self, loaded: LoadedSession) -> None:
        session_state = self.state.session
        session = loaded.snapshot.session
        agent = session_state.agent
        read_only = not session_state.allows("configure")
        agent_name = None if agent is None else agent.nickname or agent.agent_name
        session_state.title = agent_name if agent_name is not None else session.title
        self.header.set_context(
            session_title=session_state.title,
            session_detail=agent.task_description if agent else None,
            workspace=session.workspace or session_state.workspace,
        )
        status_line = self.surface.status_line
        if loaded.reasoning_state is None:
            status_line.indicator.set_model(
                _model_display_name(session.model_route or "", self.state.status.models)
            )
        self.show_reasoning(loaded.reasoning_state)
        status_line.indicator.set_subagent(
            subagent_task_status(agent) if read_only and agent else None
        )
        status_line.indicator.set_session_controls(
            () if read_only else tuple(status.label for status in loaded.session_controls)
        )
        self.apply_approval_status(session.approval_mode, unattended=session.unattended)

    def modal_open(self) -> bool:
        return len(self.app.screen_stack) > 1

    @property
    def task_error(self) -> str | None:
        return self.state.status.system.task_error

    def shortcut(self, action: str) -> str:
        for binding in Binding.make_bindings(self.app.BINDINGS):
            if binding.action in (action, f"menu('{action}')"):
                return self.app.get_key_display(binding)
        return ""


_EFFORT_RANK = {effort: rank for rank, effort in enumerate(REASONING_EFFORTS)}


def _reasoning_peak(state: ModelReasoningState) -> bool:
    """Whether the effective effort is the highest the endpoint supports."""
    efforts = state.capability.supported_efforts
    effort = state.effective.effort
    if not efforts or effort is None:
        return False
    return effort is max(efforts, key=lambda candidate: _EFFORT_RANK[candidate])


def _model_display_name(route: str, models: tuple[AvailableModel, ...]) -> str:
    if AvailableModel.is_offline_route(route):
        return ""
    model = next((candidate for candidate in models if candidate.key == route), None)
    return model_display_label(model) if model is not None else UNAVAILABLE_MODEL_LABEL


def load_window(
    app: App[int],
    client: HostClient,
    home: str | Path | None,
    theme: TuiTheme | None,
    welcome_packages: tuple[ThemePackage, ...],
) -> Window:
    packages, package_error = load_theme_packages()
    store = TuiPreferencesStore(home, themes=TUI_THEMES)
    preferences_error: str | None = None
    try:
        preferences = store.load()
    except OuroError:
        preferences = TuiPreferences()
        preferences_error = (
            f"Could not load preferences from {store.path}. Using the default settings."
        )
    theme_source = theme if theme is not None else TUI_THEMES[preferences.theme]
    saturation = (
        theme_source.saturation_level() if theme is not None else preferences.theme_saturation_level
    )
    palette = (
        theme_source.at_saturation(theme_source.saturation)
        if theme is not None
        else theme_source.at_saturation_level(saturation)
    )

    state = WindowState[CachedSessionHistory](
        client.selection,
        HistoryState(preferences.show_harness_messages),
        StatusState(TuiSystemStatus()),
        DisplayState(store, preferences, saturation),
    )

    window = Window(app, client, state, palette, (*packages, *welcome_packages), package_error)
    window.preferences_error = preferences_error
    return window

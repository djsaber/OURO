import asyncio
from collections.abc import Callable
from pathlib import Path

from textual.worker import Worker

from ouro.kernel.errors import OuroError
from ouro.tui.runtime.models import TuiBootstrap
from ouro.tui.ui.menu import loading_menu
from ouro.tui.ui.widgets import StatusLine
from ouro.tui.workflows.actions import ActionMenus
from ouro.tui.workflows.appearance import DisplayMenu, ThemeMenu
from ouro.tui.workflows.context import WorkflowContext
from ouro.tui.workflows.model_choices import ModelControls, status_model_label
from ouro.tui.workflows.sessions import SessionMenu
from ouro.tui.workspace.commands import Commands
from ouro.tui.workspace.completion import CommandCompletion
from ouro.tui.workspace.composer.drafts import TuiInputDraftStore
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.history_flow import HistoryFlow
from ouro.tui.workspace.input_flow import (
    InputFlow,
    recover_input_drafts,
    release_unused_draft_resources,
)
from ouro.tui.workspace.interaction import InteractionFlow
from ouro.tui.workspace.session_flow import SessionFlow
from ouro.tui.workspace.welcome import DEFAULT_WELCOME_STYLE, WELCOME_STYLES
from ouro.tui.workspace.window import Window


class Workspace:
    """Assemble the window's session, editor and menu operations."""

    def __init__(
        self,
        win: Window,
        home: str | Path | None,
        resume_session_id: str | None,
        show_error: Callable[[str], None],
    ) -> None:
        self.win = win
        self.resume_session_id = resume_session_id
        self.show_error = show_error
        self.interactions = InteractionFlow(
            win, lambda session_id: self.inputs.drafts.blocks_submission(session_id)
        )

        async def observe_accepted(session_id: str, selection: int, revision: int) -> None:
            await self.sessions.observe_accepted_input(session_id, selection, revision)

        async def new_session() -> None:
            await self.sessions.new_session()

        self.inputs = InputFlow(
            win,
            self.interactions,
            lambda: self.actions.providers.add_provider(),
            observe_accepted,
            TuiInputDraftStore(home),
        )
        self.history = HistoryFlow(
            win,
            lambda value: self.completion.show_command_arguments(value),
            lambda session_id: self.sessions.show_observed_session(session_id),
            new_session,
        )
        self.sessions = SessionFlow(win, self.history, self.inputs)
        self.completion = CommandCompletion(win, self.inputs, self.history)
        nav = WorkflowContext(
            client=win.client,
            theme=lambda: win.theme,
            show=win.app.push_screen,
            choose=win.app.push_screen_wait,
            notify=win.app.notify,
            loading=lambda value: loading_menu(win.app, value),
            start=win.app.run_worker,
        )
        self.models = ModelControls(
            nav,
            win.state.session,
            win.state.status,
            win.has_active_run,
            self.inputs.remember_draft_configuration,
        )
        self.actions = self.build_actions(nav)
        self.commands = Commands(
            win, self.sessions, self.inputs, self.completion, self.actions, self.models
        )

    def build_actions(self, nav: WorkflowContext) -> ActionMenus:
        win = self.win
        display = win.state.display
        sessions = SessionMenu(
            nav,
            win.state.session,
            display,
            self.sessions,
            set_title=win.set_title,
            forget_history=win.forget_history,
            forget_drafts=self.inputs.forget_input_drafts,
            sync_nodes=win.sync_session_navigation_panel,
        )
        themes = ThemeMenu(nav, display, WELCOME_STYLES[DEFAULT_WELCOME_STYLE], win.packages, win)
        preferences = DisplayMenu(
            nav,
            display,
            self.sessions.set_harness_messages,
            win.set_reasoning_expanded,
            win.set_collapse_traces,
        )
        return ActionMenus(
            sessions,
            themes,
            preferences,
            win,
            self.completion,
            end_navigation=self.history.end_navigation,
            dispatch=lambda value, source: self.commands.dispatch_command(value, source_id=source),
            set_draft_memory=self.inputs.set_input_draft_memory,
        )

    async def close(self) -> None:
        await asyncio.gather(
            *(
                job.close()
                for job in (
                    self.win.status_runner,
                    self.win.welcome_runner,
                    self.actions.themes.runner,
                    self.interactions.runner,
                    self.history.runner,
                    self.history.node_runner,
                )
            )
        )
        await self.inputs.close()
        await self.win.client.close()

    async def start_application(self) -> None:
        session_load_error: tuple[str, Exception] | None = None
        try:
            bootstrap = await self.win.client.start()
        except Exception as exc:  # noqa: BLE001 - surface boundary failures in the Host.
            if self.win.surface_available():
                self.show_error(f"OURO could not start: {exc}")
            return
        if not self.win.surface_available():
            return
        try:
            # Check owners before a missing input receipt can restore a deleted session's text.
            if (
                self.inputs.error is not None
                or self.inputs.drafts.sessions
                or self.inputs.drafts.pending
            ):
                self.inputs.drafts = await self.inputs.store.recover_stale_sessions(
                    self.win.client.sessions.session_view
                )
                self.inputs.error = None
            drafts, recovered_session = await recover_input_drafts(
                self.win.client, self.inputs.drafts
            )
            drafts = await release_unused_draft_resources(
                self.win.client,
                drafts,
                remember=self.win.state.display.preferences.input_draft_memory_enabled,
            )
            self.inputs.set_input_drafts(drafts)
            if self.resume_session_id is None:
                self.resume_session_id = recovered_session
        except (OuroError, OSError) as exc:
            self.win.notify_error("Could not finish restoring drafts", exc, severity="warning")
        self.apply_bootstrap(bootstrap)
        self.win.apply_system_status(bootstrap)
        if bootstrap.system_status.workspace is not None:
            await self.actions.remember_workspace(bootstrap.system_status.workspace)
        if self.resume_session_id is not None:
            try:
                await self.sessions.open_session(self.resume_session_id)
            except Exception as exc:  # noqa: BLE001 - invalid persisted selection is recoverable.
                await self.sessions.show_welcome(refresh_status=False)
                session_load_error = (self.resume_session_id, exc)
        else:
            await self.sessions.show_welcome(refresh_status=False)
        if self.win.state.session.projection is None:
            await self.win.refresh_reasoning_indicator()
            await self.win.refresh_approval_indicator()
        _mcp_worker: Worker[None] = self.win.app.run_worker(
            self.win.watch_mcp_status, group="mcp-status"
        )
        composer = self.win.app.query_one(Composer)
        with self.win.app.batch_update():
            composer.display = True
            composer.disabled = self.win.state.session.read_only
            await self.win.app.pop_screen()
            self.win.state.starting = False
            if not self.win.state.session.read_only:
                composer.focus()
        if session_load_error is not None:
            self.sessions.show_session_load_error(*session_load_error)

    def apply_bootstrap(self, bootstrap: TuiBootstrap) -> None:
        self.win.state.status.models = bootstrap.models
        self.win.state.status.model = status_model_label(bootstrap.current_model)
        status_line = self.win.app.query_one(StatusLine)
        status_line.indicator.set_model(self.win.state.status.model)
        status_line.indicator.set_activity("idle")

    def show_warnings(self) -> None:
        if self.win.preferences_error is not None:
            self.win.app.notify(self.win.preferences_error, severity="warning", markup=False)
        if reason := self.win.welcome_style_unavailable_reason(
            self.win.state.display.preferences.welcome_style
        ):
            selected = self.win.styles.get(self.win.state.display.preferences.welcome_style)
            label = selected.label if selected else self.win.state.display.preferences.welcome_style
            self.win.app.notify(
                f"{label} is unavailable; using {self.win.welcome_style.label}. {reason}",
                severity="warning",
                markup=False,
            )
        if self.inputs.error is not None:
            self.inputs.error_notified = True
            self.win.app.notify(self.inputs.error, severity="warning", markup=False)

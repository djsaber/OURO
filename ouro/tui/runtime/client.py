"""Window lifecycle, navigation and draft configuration."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from ouro.bootstrap import LocalSettings
from ouro.config.models import AvailableModel, ModelReasoningState
from ouro.config.plugin_settings import InstalledPlugin
from ouro.kernel.errors import ConfigError, MissingRecordError, PersistenceError
from ouro.kernel.permissions import SESSION_APPROVAL_MODES
from ouro.kernel.reasoning import ReasoningRequest, resolve_reasoning
from ouro.kernel.session import ApprovalMode as SessionApprovalMode
from ouro.kernel.session import SessionInputMode
from ouro.kernel.usage import UsageReport
from ouro.kernel.values import new_id
from ouro.local import resolve_home
from ouro.serialization.input import (
    InputFile,
    InputSkillReference,
    SourceHistory,
    UserMessageEdit,
)
from ouro.server.client import EngineClient
from ouro.skills import SkillMetadata
from ouro.tui.runtime import decoders as decode
from ouro.tui.runtime import models as m
from ouro.tui.runtime.config_gateway import ConfigGateway
from ouro.tui.runtime.models import (
    McpServerStatus,
    TaskCounts,
    TuiDailyUsage,
    TuiSessionControlStatus,
    TuiSystemStatus,
)
from ouro.tui.runtime.session_gateway import SessionGateway
from ouro.tui.runtime.state import WindowSelection
from ouro.tui.runtime.status import model_display_label
from ouro.tui.runtime.stream import EngineConnection, TuiSessionObservation, WindowStreams


class NoInputModels(ConfigError):
    """Sending the draft requires a configured provider endpoint."""


class HostClient:
    """Coordinate one window's selection, draft intent and gateway lifetime."""

    def __init__(
        self,
        *,
        home: str | Path | None = None,
        system_prompt: str | None = None,
        approval_mode: SessionApprovalMode = "ask",
        unattended: bool = False,
        client: EngineConnection | None = None,
        configuration: LocalSettings | None = None,
        publish_status_changed: Callable[[], None] | None = None,
    ) -> None:
        if home is None and isinstance(client, EngineClient):
            home = client.home
        self.home = resolve_home(home)
        self._system_prompt = system_prompt
        self._defaults = m.TuiDraftConfiguration(approval_mode=approval_mode, unattended=unattended)
        self.started = False
        self.changed = publish_status_changed or (lambda: None)
        self.selection = WindowSelection(
            approval_mode, unattended, ReasoningRequest(), self.changed
        )
        self.stream = WindowStreams(client)
        self.sessions = SessionGateway(self.selection, self.stream)
        self.config = ConfigGateway(
            self.home,
            configuration,
            self.sessions.capabilities,
            self.sessions.declarations,
            lambda: self.selection.workspace,
            self.changed,
        )

    async def start(self) -> m.TuiBootstrap:
        if self.started:
            raise RuntimeError("The window is already connected")
        await self.stream.connect(self.home)
        self.selection.workspace = str(Path.cwd())
        await asyncio.gather(
            self.stream.refresh_mcp(),
            self.sessions.refresh_commands(notify=False),
            self.config.start(),
        )
        self.started = True
        models, model = await asyncio.gather(self.config.models(), self.config.default_model())
        return m.TuiBootstrap(models, model, await self._status(models))

    async def close(self) -> None:
        self.started = False
        await self.stream.close()
        await self.config.close()

    async def system_status(self) -> m.TuiSystemStatus:
        return await self._status(await self.config.models())

    async def _status(self, models: tuple[AvailableModel, ...]) -> m.TuiSystemStatus:
        usage, skills, plugins, (counts, error) = await asyncio.gather(
            self.sessions.usage_summary(),
            self.config.skill_invocation_options(),
            self.sessions.plugins(),
            self.sessions.task_status(),
        )
        return project_system_status(
            self.selection.workspace,
            models,
            skills,
            counts,
            error,
            usage,
            self.stream.servers,
            plugins,
        )

    @property
    def draft_configuration(self) -> m.TuiDraftConfiguration:
        return m.TuiDraftConfiguration(
            model=self.selection.model_route,
            reasoning=self.selection.reasoning,
            approval_mode=self.selection.approval_mode,
            unattended=self.selection.unattended,
        )

    async def submit(
        self,
        prompt: str,
        *,
        queue_mode: SessionInputMode = "follow_up",
        skill_invocations: tuple[InputSkillReference, ...] = (),
        resource_refs: tuple[str, ...] = (),
        attachments: tuple[InputFile, ...] = (),
        on_input_accepted: Callable[[], None] | None = None,
        new_session_id: str | None = None,
        input_id: str | None = None,
        edit: UserMessageEdit | None = None,
    ) -> m.RunResult:
        revision = self.selection.revision
        sid, initial = self.selection.session_id, self.selection.model_route
        available = await self.config.models()
        if not available:
            raise NoInputModels("add a provider and endpoint before sending a message")
        source = await self._current()
        selected = await self.config.resolve_model(source.model_route)
        activations = (
            await self.config.activation_blocks(skill_invocations) if skill_invocations else []
        )
        if (
            not self.started
            or revision != self.selection.revision
            or (sid, initial) != (self.selection.session_id, self.selection.model_route)
        ):
            raise ConfigError(
                "The conversation or model changed before sending. Review and resend your draft."
            )
        if selected.provider_id == "faux" and any(
            model.provider_id != "faux" for model in available
        ):
            raise ConfigError("Select an available model with /model before sending")
        is_new_session = sid is None
        if is_new_session:
            self.selection.creating = True
        target = sid or new_session_id or new_id("ses")
        iid = input_id or new_id("queued")
        try:
            history = None if is_new_session else self.selection.source_history
            body = decode.input_payload(
                prompt, resource_refs, attachments, skill_invocations, activations, history
            )
            submit_options: dict[str, Any] = {"mode": queue_mode}
            if self._system_prompt is not None:
                submit_options["system_prompt"] = self._system_prompt
            if edit:
                submit_options["edit"] = edit.model_dump(mode="json")
            options = self.selection.options() if is_new_session else None
            if options is not None:
                options["model_route"] = selected.key
            await self.sessions.submit_input(target, iid, body, options, **submit_options)
            if is_new_session and revision == self.selection.revision:
                self.selection.session_id = target
                self.selection.model_route = None
                self.selection.creating = False
            if self.started and on_input_accepted:
                on_input_accepted()
            result = await self.stream.follow_input(target, iid)
            if revision == self.selection.revision and result.run.status == "completed":
                self.selection.source_history = None
            if source.archived:
                await self.sessions.set_session_archived(target, archived=False)
            return result
        finally:
            if is_new_session and revision == self.selection.revision:
                self.selection.creating = False

    async def new_session(self) -> AvailableModel:
        prepared = await self.prepare_new_session()
        self.activate_new_session(prepared)
        return prepared.model

    async def prepare_new_session(
        self, configuration: m.TuiDraftConfiguration | None = None
    ) -> m.TuiNewSession:
        initial_model = self.selection.model_route
        previous_route, previous_workspace = await self._leaving_session_defaults()
        if previous_route is not None:
            initial_model = previous_route
        if configuration is not None:
            initial_model = configuration.model
        warnings: list[str] = []
        draft: AvailableModel | None = None
        if initial_model is not None:
            try:
                draft = await self.config.resolve_model(initial_model)
            except ConfigError as exc:
                if configuration is not None:
                    warnings.append(
                        f"Using the default model because the draft's model is unavailable: {exc}"
                    )
                draft = None
        if draft is None:
            draft = await self.config.default_model()
            initial_model = None
        if configuration is not None:
            reasoning = configuration.reasoning if not warnings else ReasoningRequest()
            try:
                resolve_reasoning(draft.reasoning, reasoning)
            except ValueError as exc:
                warnings.append(
                    f"Using default thinking settings. The saved settings are unavailable: {exc}"
                )
                reasoning = ReasoningRequest()
            configuration = replace(configuration, model=initial_model, reasoning=reasoning)
        return m.TuiNewSession(
            draft,
            initial_model,
            previous_workspace or str(Path.cwd()),
            configuration,
            tuple(warnings),
        )

    def activate_new_session(self, prepared: m.TuiNewSession) -> None:
        self.selection.clear()
        self.selection.workspace = prepared.workspace
        self.selection.model_route = prepared.initial_model
        draft = prepared.configuration or self._defaults
        self.selection.approval_mode = draft.approval_mode
        self.selection.unattended = draft.unattended
        self.selection.reasoning = draft.reasoning

    async def _leaving_session_defaults(self) -> tuple[str | None, str | None]:
        session_id = self.selection.session_id
        if session_id is None:
            return (None, None)
        try:
            session = await self.sessions.session_view(session_id)
        except PersistenceError, MissingRecordError, FileNotFoundError, ValueError:
            return (None, None)
        return (session.model_route, session.workspace)

    async def _current(self) -> WindowSelection | m.SessionView:
        sid = self.selection.session_id
        return await self.sessions.session_view(sid) if sid else self.selection

    async def selected_model_key(self) -> str | None:
        try:
            return (await self._current()).model_route or (await self.config.default_model()).key
        except ConfigError:
            return None

    async def select_model(self, selector: str) -> AvailableModel:
        source = await self._current()
        sid = source.session_id
        model = await self.config.resolve_model(selector)
        current = source.model_route or (await self.config.default_model()).key
        requested = source.reasoning if model.key == current else ReasoningRequest()
        await self.config.reasoning(model.key, requested)
        if sid:
            await self.sessions.update_meta(sid, model_route=model.key, reasoning=asdict(requested))
        else:
            self.selection.model_route, self.selection.reasoning = model.key, requested
        self.changed()
        return model

    async def tool_approval_catalog(self) -> m.ToolApprovalCatalog:
        (catalog, permissions, servers), plugins = await asyncio.gather(
            self.config.tool_settings(), self.sessions.plugins()
        )
        reviewers = catalog.get("approval_reviewers") or ()
        return m.ToolApprovalCatalog(
            permissions=permissions,
            reviewers=tuple(sorted({str(item) for item in reviewers})),
            plugins=plugins,
            mcp_servers=servers,
            tools=decode.tool_options(catalog, permissions, servers),
        )

    async def session_status(
        self,
    ) -> tuple[
        ModelReasoningState | None,
        tuple[m.TuiSessionControlStatus, ...],
        SessionApprovalMode,
        bool,
    ]:
        source = await self._current()
        try:
            state = await self.config.reasoning(source.model_route, source.reasoning)
        except ConfigError:
            state = None
        modes = source.active_modes if isinstance(source, m.SessionView) else ()
        return (
            state,
            controls(modes),
            source.approval_mode,
            source.unattended,
        )

    async def session_approval(self) -> tuple[SessionApprovalMode, bool]:
        source = await self._current()
        return source.approval_mode, source.unattended

    async def session_approval_mode(self) -> SessionApprovalMode:
        return (await self._current()).approval_mode

    async def session_unattended(self) -> bool:
        return (await self._current()).unattended

    async def set_session_approval_mode(
        self, mode: SessionApprovalMode, *, unattended: bool | None = None
    ) -> SessionApprovalMode:
        if mode not in SESSION_APPROVAL_MODES:
            raise ValueError(f"invalid approval mode: {mode}")
        if self.selection.session_id:
            changes = {} if unattended is None else {"unattended": unattended}
            await self.sessions.update_meta(
                self.selection.session_id, approval_mode=mode, **changes
            )
        else:
            self.selection.approval_mode = mode
            if unattended is not None:
                self.selection.unattended = unattended
        self.changed()
        return mode

    async def set_session_unattended(self, unattended: bool) -> bool:
        if self.selection.session_id:
            await self.sessions.update_meta(self.selection.session_id, unattended=unattended)
        else:
            self.selection.unattended = unattended
        self.changed()
        return unattended

    async def session_reasoning(self) -> ModelReasoningState:
        source = await self._current()
        return await self.config.reasoning(source.model_route, source.reasoning)

    async def set_session_reasoning(self, request: ReasoningRequest) -> ModelReasoningState:
        source = await self._current()
        sid = source.session_id
        state = await self.config.reasoning(source.model_route, request)
        if sid:
            await self.sessions.update_meta(sid, reasoning=asdict(state.requested))
        else:
            self.selection.model_route, self.selection.reasoning = (
                state.model.key,
                state.requested,
            )
        self.changed()
        return state

    async def source_progress(self, session_id: str) -> SourceHistory | None:
        session = await self.sessions.session_view(session_id)
        if not session.side_source_id:
            return None
        model = await self.config.resolve_model(session.model_route)
        return await self.sessions.source_progress(session_id, model.context_budget.input_tokens)

    async def load_session(self, session_id: str) -> m.LoadedSession:
        observation = await self.observe_session(session_id)
        try:
            self.activate_observation(observation)
            return observation.loaded
        finally:
            observation.subscription.close()

    def activate_observation(
        self, observation: TuiSessionObservation, *, source_history: SourceHistory | None = None
    ) -> None:
        self.selection.clear()
        self.selection.session_id = observation.control_session.session_id
        self.selection.workspace = observation.control_session.workspace
        self.selection.source_history = source_history
        self.selection.archived = observation.control_session.archived
        self.selection.model_route = None

    async def observe_session(self, session_id: str) -> TuiSessionObservation:
        subscription = await self.stream.observe(session_id)
        try:
            loaded = await self.load_observation_snapshot(subscription.initial_snapshot)
            session = loaded.snapshot.session
            control = (
                session
                if session.kind == "primary"
                else await self.sessions.session_view(session.root_session_id)
            )
            if control.kind != "primary":
                raise PersistenceError("Could not find the main conversation for this subagent.")
            return TuiSessionObservation(loaded, subscription, control)
        except BaseException:
            subscription.close()
            raise

    async def load_observation_snapshot(
        self, snapshot: m.SessionObservationSnapshot
    ) -> m.LoadedSession:
        try:
            reasoning = await self.config.reasoning(
                snapshot.session.model_route, snapshot.session.reasoning
            )
        except ConfigError:
            reasoning = None
        return m.LoadedSession(
            snapshot=snapshot,
            session_controls=controls(snapshot.session.active_modes),
            approval_mode=snapshot.session.approval_mode,
            unattended=snapshot.session.unattended,
            reasoning_state=reasoning,
        )


_PLUGIN_ISSUE_STATUSES = frozenset(
    {
        "invalid",
        "incompatible",
        "needs_configuration",
        "degraded",
        "blocked",
        "failed",
    }
)


def project_usage_system_status(
    status: TuiSystemStatus,
    usage: UsageReport,
) -> TuiSystemStatus:
    """Project canonical ledger totals and recent daily detail into the Host view."""

    totals = usage.totals
    return replace(
        status,
        usage_request_count=totals.requests,
        usage_input_tokens=totals.input_tokens,
        usage_output_tokens=totals.output_tokens,
        usage_cache_read_tokens=totals.cache_read_tokens,
        usage_daily=tuple(
            TuiDailyUsage(
                date=day,
                request_count=detail.requests,
                input_tokens=detail.input_tokens,
                output_tokens=detail.output_tokens,
                cache_read_tokens=detail.cache_read_tokens,
            )
            for day, detail in sorted(usage.by_day.items())[-10:]
        ),
    )


def project_mcp_system_status(
    status: TuiSystemStatus,
    servers: tuple[McpServerStatus, ...],
) -> TuiSystemStatus:
    """Project one live MCP snapshot into the shared TUI system summary."""

    connected_count = 0
    tool_count = 0
    connecting_count = 0
    failed_count = 0
    for server in servers:
        if server.status == "connected":
            connected_count += 1
            tool_count += server.tool_count
        elif server.status in {"starting", "reconnecting"}:
            connecting_count += 1
        elif server.status == "failed":
            failed_count += 1
    return replace(
        status,
        mcp_connected_count=connected_count,
        mcp_total_count=len(servers),
        mcp_tool_count=tool_count,
        mcp_connecting_count=connecting_count,
        mcp_failed_count=failed_count,
    )


def project_plugin_system_status(
    status: TuiSystemStatus,
    plugins: tuple[tuple[str, str], ...],
) -> TuiSystemStatus:
    """Project the canonical plugin catalog into the shared TUI summary."""

    active_names: list[str] = []
    issue_count = 0
    for name, plugin_status in plugins:
        if plugin_status in {"active", "ready"}:
            active_names.append(name)
        if plugin_status in _PLUGIN_ISSUE_STATUSES:
            issue_count += 1
    return replace(
        status,
        plugin_active_count=len(active_names),
        plugin_total_count=len(plugins),
        plugin_issue_count=issue_count,
        plugin_active_names=tuple(sorted(active_names)),
    )


def controls(modes: tuple[str, ...]) -> tuple[TuiSessionControlStatus, ...]:
    return tuple(
        TuiSessionControlStatus(
            mode, mode.rsplit(".", 1)[-1].replace("_", " ").replace("-", " ").title()
        )
        for mode in modes
    )


def project_system_status(
    workspace: str | None,
    models: tuple[AvailableModel, ...],
    skills: tuple[SkillMetadata, ...],
    counts: TaskCounts,
    error: str | None,
    usage: UsageReport,
    servers: tuple[McpServerStatus, ...],
    plugins: tuple[InstalledPlugin, ...],
) -> TuiSystemStatus:
    status = TuiSystemStatus(
        workspace=workspace,
        model_names=tuple(sorted(map(model_display_label, models), key=str.casefold)),
        model_count=len(models),
        skill_count=len(skills),
        skill_names=tuple(i.name for i in skills),
        task_counts=counts,
        task_error=error,
    )
    status = project_usage_system_status(status, usage)
    status = project_mcp_system_status(status, servers)
    return project_plugin_system_status(status, tuple((p.display_name, p.status) for p in plugins))

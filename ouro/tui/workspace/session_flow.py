import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial

from textual.worker import Worker

from ouro.kernel.errors import (
    MissingRecordError,
    OuroError,
    PersistenceError,
)
from ouro.kernel.session import DEFAULT_SESSION_TITLE
from ouro.serialization.input import InputContent
from ouro.tui.runtime.models import (
    AgentInteractionSummary,
    AgentTreeNode,
    AgentTreeSnapshot,
    LoadedSession,
    SessionHistoryAnchor,
    SessionObservationBatch,
    SessionObservationSnapshot,
    SessionView,
)
from ouro.tui.runtime.stream import (
    SessionProjection,
    TuiSessionObservation,
    WindowObservation,
    WindowTree,
    subagent_task_status,
)
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.model_choices import status_model_label
from ouro.tui.workspace.conversation.history_models import TranscriptEntry
from ouro.tui.workspace.conversation.tools import is_terminal_tool
from ouro.tui.workspace.history_flow import HistoryFlow
from ouro.tui.workspace.input_flow import InputFlow
from ouro.tui.workspace.window import Window


@dataclass(slots=True)
class PreparedHistory:
    snapshot: SessionObservationSnapshot
    projection: SessionProjection
    transcript: tuple[TranscriptEntry, ...]
    active_stream_tail: tuple[str, str]
    retained_anchor: SessionHistoryAnchor | None
    retained_before_cursor: int | None
    retained_run_ids: frozenset[str]


@dataclass(eq=False, repr=False)
class SessionFlow:
    win: Window
    history: HistoryFlow
    inputs: InputFlow

    async def show_welcome(self, *, refresh_status: bool = True) -> None:
        selection = self.win.state.session
        if not self.win.surface_available():
            return
        configuration = self.inputs.drafts.welcome_configuration
        if (
            selection.session_id is None
            and self.win.state.display.preferences.input_draft_memory_enabled
            and configuration is not None
            and configuration != self.win.client.draft_configuration
        ):
            prepared = await self.win.client.prepare_new_session(configuration)
            self.win.client.activate_new_session(prepared)
            self.win.surface.status_line.indicator.set_model(status_model_label(prepared.model))
            for warning in prepared.warnings:
                self.win.app.notify(warning, severity="warning", markup=False)
            await self.win.refresh_reasoning_indicator()
            await self.win.refresh_approval_indicator()
        self.inputs.remember_draft_configuration()
        workspace = self.inputs.drafts.welcome_workspace
        if (
            selection.session_id is None
            and not self.inputs.drafts.welcome.is_empty
            and workspace is not None
            and workspace != selection.workspace
        ):
            try:
                await selection.set_workspace(workspace)
                self.win.header.set_context(workspace=self.win.state.session.workspace)
                self.win.render_welcome()
            except (OuroError, ValueError) as exc:
                self.win.notify_error("Could not restore the workspace", exc, severity="warning")
        self.win.transcript.hide_inherited = False
        self.win.apply_welcome_mode(True)
        await self.win.conversation.show_welcome()
        if not self.win.surface_available():
            return
        self.inputs.restore_input_draft(selection.session_id)
        if refresh_status:
            self.win.start_welcome_status_refresh()

    async def new_session(self) -> None:
        session_state = self.win.state.session
        history = self.win.state.history
        session_state.load_generation += 1
        generation = session_state.load_generation
        try:
            prepared = await self.win.client.prepare_new_session(
                self.inputs.drafts.welcome_configuration
                if self.win.state.display.preferences.input_draft_memory_enabled
                else None
            )
        except Exception as exc:  # noqa: BLE001 - keep the current view on failure.
            self.win.notify_error("Could not start a new conversation", exc)
            return
        if self.win.state.closing or generation != session_state.load_generation:
            return
        async with session_state.surface_lock:
            if self.win.state.closing or generation != session_state.load_generation:
                return
            self.win.client.activate_new_session(prepared)
            generation = session_state.load_generation
            self.inputs.remember_draft_configuration()
            for warning in prepared.warnings:
                self.win.app.notify(warning, severity="warning", markup=False)
            model = prepared.model
            with self.win.app.batch_update():
                self.history.switch_history(None)
                self.replace_observation(None)
                session_state.projection = None
                history.anchor = None
                history.next_before_seq = None
                history.request = None
                history.load_failed = False
                session_state.agent = None
                self.win.surface.composer.set_class(False, "read-only-session")
                self.win.state.interaction.pending = None
                self.install_tree(None)
                session_state.title = DEFAULT_SESSION_TITLE
                self.win.render_welcome()
                self.win.header.set_context(
                    session_title=session_state.title,
                    workspace=self.win.state.session.workspace,
                )
                status_line = self.win.surface.status_line
                status_line.indicator.set_model(status_model_label(model))
                status_line.indicator.set_activity("idle")
                status_line.set_context(None)
                status_line.indicator.set_subagent(None)
                status_line.indicator.set_session_controls(())
                self.inputs.interactions.sync_interaction(None)
                self.win.set_queue(())
        await self.win.refresh_approval_indicator()
        await self.win.refresh_reasoning_indicator()
        if generation == session_state.load_generation:
            await self.show_welcome()

    async def open_session(self, session_id: str) -> None:
        self.win.surface.status_line.indicator.set_activity("loading_session")
        await self.show_observed_session(session_id, select=True)

    async def show_observed_session(self, session_id: str, *, select: bool = False) -> None:
        session_state = self.win.state.session
        session_state.load_generation += 1
        generation = session_state.load_generation
        observation: TuiSessionObservation | None = None
        try:
            observation = await self.win.client.observe_session(session_id)
            select_control = (
                select
                or observation.control_session.session_id != self.win.state.session.session_id
            )
            await self.install_session_surface(
                observation.loaded,
                subscription=observation.subscription,
                generation=generation,
                selection=observation if select_control else None,
            )
        except Exception, asyncio.CancelledError:
            if generation == session_state.load_generation:
                self.restore_projection_activity(session_state.projection)
            raise
        finally:
            if (
                observation is not None
                and session_state.observation is not observation.subscription
            ):
                observation.subscription.close()

    def show_session_load_error(
        self,
        session_id: str,
        error: Exception,
    ) -> None:
        self.win.app.push_screen(self.session_load_error_screen(session_id, str(error)))

    def session_load_error_screen(
        self,
        session_id: str,
        error: str,
    ) -> ChoiceScreen:
        return ChoiceScreen(
            title="COULD NOT OPEN CONVERSATION",
            placeholder=None,
            choices=(
                Choice(
                    "close",
                    "Close",
                    description=f"Could not open {session_id}:\n{error}",
                    description_accent=self.win.theme.failure,
                ),
            ),
        )

    def replace_observation(self, subscription: WindowObservation | None) -> None:
        if self.win.state.closing:
            if subscription is not None:
                subscription.close()
            return
        previous = self.win.state.session.observation
        if previous is subscription:
            return
        if previous is not None:
            previous.close()
        self.win.state.session.observation = subscription
        if subscription is None:
            return

        _worker: Worker[None] = self.win.app.run_worker(
            partial(self.consume_observation, subscription),
            name=f"observe-{subscription.session_id}",
            group="session-observation",
            exclusive=True,
        )

    async def consume_observation(self, subscription: WindowObservation) -> None:
        session = self.win.state.session
        try:
            async for batch in subscription:
                if self.win.state.closing or session.observation is not subscription:
                    return
                if (metadata := batch.metadata) is not None:
                    async with session.surface_lock:
                        if self.win.state.closing or session.observation is not subscription:
                            return
                        if (
                            session.projection
                            and session.projection.history_epoch == batch.history_epoch
                        ):
                            grants_changed = (
                                session.projection.allowed_tools != metadata.allowed_tools
                            )
                            session.projection.apply_metadata(metadata)
                            command = self.win.choices.argument_command
                            if grants_changed and command and command.presence_toggle:
                                context = self.win.surface.composer.command_context()
                                if context:
                                    self.history.refresh_options(context[0])
                            if session.allows("submit"):
                                session.title = metadata.title
                                self.win.set_title(metadata.title)
                                self.win.apply_approval_status(
                                    metadata.approval_mode, unattended=metadata.unattended
                                )
                    continue
                if (snapshot := batch.snapshot) is not None:
                    if session.projection and session.projection.is_queue_update(snapshot):
                        async with self.win.state.interaction.queue_lock, session.surface_lock:
                            if self.win.state.closing or session.observation is not subscription:
                                return
                            if session.allows("submit"):
                                self.win.set_queue(snapshot.queued_inputs, waiting=True)
                        continue
                    loaded = await self.win.client.load_observation_snapshot(snapshot)
                    await self.install_session_surface(loaded, subscription=subscription)
                    continue
                if batch.events:
                    await self.present_observation_events(subscription, batch)
        except Exception as exc:  # noqa: BLE001 - observation failure is local to this view.
            if self.win.state.session.observation is subscription and not self.win.state.closing:
                self.win.notify_error("Conversation updates interrupted", exc)
        finally:
            subscription.close()

    async def observe_accepted_input(self, session_id: str, view_revision: int) -> None:
        session_state = self.win.state.session
        if (
            self.win.state.closing
            or view_revision != session_state.revision
            or self.win.state.session.session_id != session_id
            or (
                session_state.projection is not None
                and session_state.projection.session_id != session_id
            )
        ):
            return
        current = session_state.observation
        if current is not None and current.session_id == session_id and not current.closed:
            return
        generation = session_state.load_generation
        observation = await self.win.client.observe_session(session_id)
        try:
            await self.install_session_surface(
                observation.loaded, subscription=observation.subscription, generation=generation
            )
        finally:
            if session_state.observation is not observation.subscription:
                observation.subscription.close()

    async def install_session_surface(
        self,
        loaded: LoadedSession,
        *,
        subscription: WindowObservation,
        generation: int | None = None,
        selection: TuiSessionObservation | None = None,
    ) -> bool:
        session_state = self.win.state.session
        session = loaded.snapshot.session

        def stale() -> bool:
            if self.win.state.closing:
                return True
            if generation is None:
                return session_state.observation is not subscription
            return generation != session_state.load_generation

        if stale():
            return False
        tree = await self.navigation_tree(session)
        try:
            async with session_state.surface_lock:
                if stale():
                    return False
                prepared = await self.prepare_history(loaded)
                if stale():
                    return False
                nodes = (
                    tree.initial_snapshot.nodes
                    if tree is not session_state.tree
                    else session_state.nodes.values()
                )
                agent = next(
                    (
                        node
                        for node in nodes
                        if node.session_id == session.session_id
                        and node.delegation_id == session.delegation_id
                    ),
                    None,
                )
                if session.kind == "subagent" and agent is None:
                    raise PersistenceError(
                        f"subagent session {session.session_id} is absent from "
                        f"Agent tree {session.agent_root_session_id}"
                    )
                with self.win.app.batch_update():
                    await self.mount_session(loaded, prepared, agent, selection, tree)
                self.replace_observation(subscription)
                return True
        finally:
            if tree is not session_state.tree:
                tree.close()

    async def prepare_history(self, loaded: LoadedSession) -> PreparedHistory:
        session_state = self.win.state.session
        history = self.win.state.history
        session = loaded.snapshot.session
        snapshot, retained_prefix, retained_anchor = await self.history.prepare_retained_history(
            loaded.snapshot, session_state.revision
        )
        retained_run_ids: frozenset[str] = frozenset()
        retained_before_cursor: int | None = None
        if retained_anchor is not None:
            cached = history.sessions.get(session.session_id)
            if session_state.visible_id == session.session_id:
                retained_run_ids = frozenset(history.run_ids)
                retained_before_cursor = history.next_before_seq
            elif cached is not None:
                retained_run_ids = cached.run_ids
                retained_before_cursor = cached.next_before_seq
        projection, transcript, active_stream_tail = await asyncio.to_thread(
            self.history.prepare_loaded_session,
            snapshot,
            self.win.state.status.models,
            show_harness_messages=self.win.state.display.preferences.show_harness_messages,
        )
        if retained_prefix:
            transcript = (*retained_prefix, *transcript)
        return PreparedHistory(
            snapshot,
            projection,
            transcript,
            active_stream_tail,
            retained_anchor,
            retained_before_cursor,
            retained_run_ids,
        )

    async def navigation_tree(self, session: SessionView) -> WindowTree:
        root = session.side_source_id or session.agent_root_session_id
        current = self.win.state.session.tree
        if current and current.root_session_id == root:
            return current
        try:
            return await self.win.client.stream.subscribe_agent_tree(root)
        except (FileNotFoundError, MissingRecordError, PersistenceError) as exc:
            if not session.side_source_id:
                raise
            self.win.app.notify(
                f"Main conversation unavailable. {exc}", severity="warning", markup=False
            )
            return await self.win.client.stream.subscribe_agent_tree(session.agent_root_session_id)

    def handoff_draft(
        self, session: SessionView, agent: AgentTreeNode | None, select: bool
    ) -> None:
        session_state = self.win.state.session
        visible_session_id = session_state.visible_id
        tree_root = session_state.root_id
        sides = session_state.side_sessions
        read_only = agent is not None
        composer = self.win.surface.composer
        if visible_session_id != session.session_id:
            composer.set_temporary_reply(False, leaving_session=visible_session_id)
        side_switch = bool(sides) and (
            visible_session_id == tree_root
            or any(s.session_id == visible_session_id for s in sides)
            or session_state.agent is not None
            and session_state.agent.root_session_id == tree_root
        )
        if (
            session_state.allows("submit")
            and visible_session_id != session.session_id
            and (side_switch or read_only and visible_session_id == session.agent_root_session_id)
        ):
            self.inputs.remember_composer(
                visible_session_id, composer.draft_content, composer.context_element
            )
        if read_only and visible_session_id != session.session_id:
            composer.bind_history(session.session_id)
            composer.load_input(InputContent())
        elif not read_only and not session_state.allows("submit"):
            returning_to_owner = (
                session_state.agent is not None
                and session_state.agent.root_session_id == session.session_id
            )
            self.inputs.restore_input_draft(
                session.session_id, retain=side_switch or returning_to_owner
            )
        elif not read_only and visible_session_id != session.session_id and select:
            self.inputs.restore_input_draft(session.session_id, retain=side_switch)
        session_state.agent = agent
        composer.set_class(read_only, "read-only-session")
        self.win.sync_session_navigation_panel(session.session_id)
        if visible_session_id != session.session_id:
            session_state.projection = None
            self.win.state.interaction.pending = None
            self.inputs.interactions.sync_interaction(None)

    async def mount_session(
        self,
        loaded: LoadedSession,
        prepared: PreparedHistory,
        agent: AgentTreeNode | None,
        selection: TuiSessionObservation | None,
        tree: WindowTree,
    ) -> None:
        session_state = self.win.state.session
        session = loaded.snapshot.session
        visible_session_id = session_state.visible_id
        read_only = agent is not None
        conversation = self.win.conversation
        projection = prepared.projection
        snapshot = prepared.snapshot
        reusable_history = self.history.switch_history(session.session_id)
        if (
            reusable_history
            and reusable_history.anchor
            and reusable_history.anchor.history_epoch != session.history_epoch
        ):
            reusable_history = None
        self.win.transcript.hide_inherited = session.side_source_id is not None
        await conversation.load_transcript(
            prepared.transcript,
            held_scroll_y=reusable_history.scroll_y if reusable_history else None,
            reusable_history=reusable_history.state if reusable_history else None,
            active_tools=projection.activity.tool_calls
            if visible_session_id == session.session_id
            and not all(is_terminal_tool(t) for t in projection.activity.tool_calls)
            else (),
        )
        if selection is not None or (
            session_state.visible_id is not None and session_state.visible_id != session.session_id
        ):
            session_state.revision += 1
        if selection is not None:
            self.win.client.activate_observation(selection)
        self.install_tree(tree)
        self.handoff_draft(session, agent, selection is not None)
        self.win.apply_welcome_mode(False)
        self.history.install_cursor(
            snapshot,
            prepared.retained_anchor,
            prepared.retained_before_cursor,
            prepared.retained_run_ids,
            hide_inherited=self.win.transcript.hide_inherited,
        )
        self.win.set_queue(
            () if read_only else snapshot.queued_inputs,
            waiting=session.active_run_id is not None,
        )
        await self.restore_projection(
            projection,
            active_stream_tail=prepared.active_stream_tail,
        )
        conversation.sync_agents(tuple(session_state.nodes.values()))
        self.win.show_session_status(loaded)
        self.win.sync_composer_placeholder()
        self.inputs.interactions.sync_input_state(self.win.state.interaction.pending, focus=True)

    def apply_tree(self, snapshot: AgentTreeSnapshot) -> None:
        state = self.win.state.session
        state.nodes = {node.delegation_id: node for node in snapshot.nodes}
        state.side_sessions = snapshot.side_sessions
        state.root_status = snapshot.main_status
        self.win.sync_session_navigation_panel()

    def install_tree(self, subscription: WindowTree | None) -> None:
        state = self.win.state.session
        if subscription is state.tree:
            return
        if state.tree:
            state.tree.close()
        state.tree = subscription
        if not subscription:
            state.nodes.clear()
            state.side_sessions = ()
            self.win.sync_session_navigation_panel()
            return
        self.apply_tree(subscription.initial_snapshot)
        self.win.start(
            partial(self.consume_agent_tree, subscription), group="agent-tree", exclusive=True
        )

    async def consume_agent_tree(self, subscription: WindowTree) -> None:
        session_state = self.win.state.session
        try:
            async for snapshot in subscription:
                async with session_state.surface_lock:
                    if self.win.state.closing or session_state.tree is not subscription:
                        return
                    previous = session_state.nodes
                    nodes = snapshot.nodes
                    self.apply_tree(snapshot)
                    if nodes == tuple(previous.values()):
                        continue
                    if pending_requests(previous.values()) != pending_requests(nodes):
                        self.inputs.interactions.request_agent_interactions()
                    if self.win.surface_available():
                        self.win.conversation.sync_agents(nodes)
                        visible_agent = session_state.agent
                        if visible_agent is not None:
                            updated_agent = session_state.nodes.get(visible_agent.delegation_id)
                            if updated_agent is not None:
                                session_state.agent = updated_agent
                                self.win.surface.status_line.indicator.set_subagent(
                                    subagent_task_status(updated_agent)
                                )
                        self.win.sync_session_navigation_panel()
        except StopAsyncIteration, asyncio.CancelledError:
            return
        finally:
            subscription.close()

    async def present_observation_events(
        self, subscription: WindowObservation, batch: SessionObservationBatch
    ) -> None:
        session_state = self.win.state.session
        async with session_state.surface_lock:
            if self.win.state.closing or session_state.observation is not subscription:
                return
            projection = session_state.projection
            if projection is None:
                return
            conversation = self.win.conversation
            previous_activity = projection.activity.activity
            for event in batch.events:
                if not projection.apply(event):
                    continue
                if event.kind == "text_delta":
                    conversation.finish_reasoning(projection.reasoning_duration_seconds)
                    await conversation.append_assistant(event.payload["text"])
                elif event.kind == "reasoning_delta":
                    await conversation.append_reasoning(
                        event.payload["text"],
                        started_at=projection.reasoning_started_at,
                    )
                elif event.kind == "tool_call_delta":
                    await conversation.sync_tools(projection.activity.tool_calls)
            if projection.activity.activity != previous_activity:
                self.win.sync_activity(projection.activity)

    def restore_projection_activity(
        self,
        projection: SessionProjection | None,
    ) -> None:
        if projection is None:
            self.win.surface.status_line.indicator.set_activity("idle")
        else:
            self.win.sync_activity(projection.activity)

    async def restore_projection(
        self,
        projection: SessionProjection,
        *,
        active_stream_tail: tuple[str, str],
    ) -> None:
        if self.win.state.session.projection is not projection:
            self.win.state.interaction.agents = ()
        self.win.state.session.projection = projection
        self.win.sync_activity(projection.activity)
        if not self.win.state.session.allows("submit"):
            self.win.state.interaction.pending = None
            self.inputs.interactions.sync_interaction(None)
        else:
            self.inputs.interactions.refresh_interaction(
                refresh_agents=any(
                    node.pending_interactions for node in self.win.state.session.nodes.values()
                )
            )
        conversation = self.win.conversation
        reasoning, answer = active_stream_tail
        if projection.activity.run_id is not None:
            conversation.begin_model_request(run_id=projection.activity.run_id)
        await conversation.sync_tools(projection.activity.tool_calls)
        if reasoning:
            await conversation.append_reasoning(
                reasoning,
                started_at=projection.reasoning_started_at,
            )
            if projection.reasoning_duration_seconds is not None:
                conversation.finish_reasoning(projection.reasoning_duration_seconds)
        if answer:
            await conversation.append_assistant(answer)

    async def set_harness_messages(self, enabled: bool) -> bool:
        try:
            if not await self.win.state.display.update_preferences(show_harness_messages=enabled):
                return True
        except OuroError as exc:
            self.win.notify_error("Could not save display preferences", exc)
            return False
        session_id = self.win.state.session.visible_id
        if session_id is not None:
            await self.show_observed_session(session_id)
        return True


def pending_requests(
    nodes: Iterable[AgentTreeNode],
) -> dict[str, tuple[AgentInteractionSummary, ...]]:
    return {
        node.delegation_id: node.pending_interactions for node in nodes if node.pending_interactions
    }

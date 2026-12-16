import asyncio
from dataclasses import dataclass, replace
from functools import partial

from textual.worker import Worker

from ouro.kernel.errors import (
    ConfigError,
    ConflictError,
    MissingRecordError,
    OuroError,
    PersistenceError,
)
from ouro.kernel.session import DEFAULT_SESSION_TITLE
from ouro.serialization.input import InputContent
from ouro.tui.runtime.models import (
    AgentTreeNode,
    LoadedSession,
    SessionObservationBatch,
    SessionView,
)
from ouro.tui.runtime.stream import (
    SessionProjection,
    TuiSessionObservation,
    WindowObservation,
    WindowTree,
    _subagent_task_status,
)
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.ui.widgets import BrandHeader, StatusLine
from ouro.tui.workflows.model_choices import status_model_label
from ouro.tui.workflows.sessions import _side_session_nodes
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.conversation.tools import is_terminal_tool
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.history_flow import HistoryFlow
from ouro.tui.workspace.input_flow import InputFlow
from ouro.tui.workspace.window import Window


@dataclass(eq=False, repr=False)
class SessionFlow:
    win: Window
    history: HistoryFlow
    inputs: InputFlow

    async def show_welcome(self, *, refresh_status: bool = True) -> None:
        status = self.win.state.status
        selection = self.win.client.selection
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
            status.model = status_model_label(prepared.model)
            self.win.app.query_one(StatusLine).indicator.set_model(status.model)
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
                status.workspace = await selection.set_workspace(workspace)
                status.system = replace(status.system, workspace=status.workspace)
                self.win.app.query_one(BrandHeader).set_context(workspace=status.workspace)
                self.win.app.query_one(ConversationView).set_system_status(status.system)
            except (OuroError, ValueError) as exc:
                self.win.notify_error("Could not restore the workspace", exc, severity="warning")
        await self.win.app.query_one(ConversationView).show_welcome()
        if not self.win.surface_available():
            return
        await self.inputs.restore_input_draft(selection.session_id)
        if refresh_status:
            self.win.app.call_after_refresh(self.win.start_welcome_status_refresh)

    async def new_session(self) -> None:
        session_state = self.win.state.session
        history = self.win.state.history
        status = self.win.state.status
        session_state.revision += 1
        revision = session_state.revision
        try:
            prepared = await self.win.client.prepare_new_session(
                self.inputs.drafts.welcome_configuration
                if self.win.state.display.preferences.input_draft_memory_enabled
                else None
            )
        except Exception as exc:  # noqa: BLE001 - keep the current view on failure.
            self.win.notify_error("Could not start a new conversation", exc)
            return
        if self.win.state.closing or revision != session_state.revision:
            return
        async with session_state.surface_lock:
            if self.win.state.closing or revision != session_state.revision:
                return
            self.win.client.activate_new_session(prepared)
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
                session_state.read_only = False
                session_state.is_side = False
                session_state.agent = None
                self.win.app.query_one(Composer).set_class(False, "read-only-session")
                self.win.state.interaction.pending = None
                await self.replace_agent_tree(None)
                session_state.title = DEFAULT_SESSION_TITLE
                status.workspace = self.win.client.selection.workspace or status.system.workspace
                status.system = replace(status.system, workspace=status.workspace)
                self.win.app.query_one(ConversationView).set_system_status(status.system)
                self.win.app.query_one(BrandHeader).set_context(
                    session_title=session_state.title,
                    workspace=status.workspace,
                )
                status_line = self.win.app.query_one(StatusLine)
                status.model = status_model_label(model)
                status_line.indicator.set_model(status.model)
                status_line.indicator.set_activity("idle")
                status_line.set_context(None)
                status_line.indicator.set_subagent(None)
                status_line.indicator.set_session_controls(())
                self.inputs.interactions.sync_interaction(None)
                await self.win.refresh_approval_indicator()
                await self.win.refresh_reasoning_indicator()
                self.win.app.query_one(QueuedInputPanel).set_inputs(())
                await self.show_welcome()

    async def open_session(self, session_id: str) -> None:
        self.win.app.query_one(StatusLine).indicator.set_activity("loading_session")
        await self.show_observed_session(session_id, select=True)

    async def show_observed_session(
        self, session_id: str, *, select: bool = False, inherit_progress: bool = True
    ) -> None:
        session_state = self.win.state.session
        session_state.revision += 1
        revision = session_state.revision
        observation: TuiSessionObservation | None = None
        try:
            observation = await self.win.client.observe_session(session_id)
            select_control = (
                select
                or observation.control_session.session_id != self.win.client.selection.session_id
                or observation.loaded.snapshot.session.side_source_id is not None
            )
            await self.install_session_surface(
                observation.loaded,
                subscription=observation.subscription,
                revision=revision,
                selection=observation if select_control else None,
                inherit_progress=inherit_progress,
            )
        except Exception, asyncio.CancelledError:
            if revision == session_state.revision:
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
        previous = subscription.initial_snapshot
        turn_id = subscription.turn_id
        try:
            async for batch in subscription:
                if self.win.state.closing or session.observation is not subscription:
                    return
                if (snapshot := batch.snapshot) is not None:
                    revision = session.revision
                    if (
                        turn_id is not None
                        and turn_id == subscription.turn_id
                        and session.projection is not None
                        and session.projection.is_queue_update(previous, snapshot)
                    ):
                        async with self.win.state.interaction.queue_lock:
                            if self.win.state.closing or session.observation is not subscription:
                                return
                            if not session.read_only:
                                self.win.app.query_one(QueuedInputPanel).set_inputs(
                                    snapshot.queued_inputs, waiting=True
                                )
                        continue
                    previous, turn_id = snapshot, subscription.turn_id
                    loaded = await self.win.client.load_observation_snapshot(snapshot)
                    if not await self.install_session_surface(
                        loaded, subscription=subscription, revision=revision
                    ):
                        return
                    continue
                if batch.events:
                    await self.present_observation_events(subscription, batch)
        except Exception as exc:  # noqa: BLE001 - observation failure is local to this view.
            if self.win.state.session.observation is subscription and not self.win.state.closing:
                self.win.notify_error("Conversation updates interrupted", exc)
        finally:
            subscription.close()

    async def observe_accepted_input(
        self, session_id: str, selection_revision: int, view_revision: int
    ) -> None:
        session_state = self.win.state.session
        if (
            self.win.state.closing
            or view_revision != session_state.revision
            or selection_revision != self.win.client.selection.revision
            or self.win.client.selection.session_id != session_id
            or (
                session_state.projection is not None
                and session_state.projection.session_id != session_id
            )
        ):
            return
        current = session_state.observation
        if current is not None and current.session_id == session_id and not current.closed:
            return
        observation = await self.win.client.observe_session(session_id)
        try:
            await self.install_session_surface(
                observation.loaded, subscription=observation.subscription, revision=view_revision
            )
        finally:
            if session_state.observation is not observation.subscription:
                observation.subscription.close()

    async def install_session_surface(
        self,
        loaded: LoadedSession,
        *,
        subscription: WindowObservation,
        revision: int,
        selection: TuiSessionObservation | None = None,
        inherit_progress: bool = True,
    ) -> bool:
        session_state = self.win.state.session
        history = self.win.state.history
        session = loaded.snapshot.session
        snapshot, retained_prefix, retained_anchor = await self.history.prepare_retained_history(
            loaded.snapshot, revision
        )
        if self.win.state.closing or revision != session_state.revision:
            return False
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
        if self.win.state.closing or revision != session_state.revision:
            return False
        tree_root = session.agent_root_session_id
        navigation_source = None
        progress = None
        warning = None
        if session.side_source_id is not None:
            try:
                navigation_source = await self.win.client.sessions.session_view(
                    session.side_source_id
                )
                if session_state.visible_id == session.session_id:
                    progress = self.win.client.selection.source_history
                elif selection is not None and inherit_progress:
                    progress = await self.win.client.source_progress(session.session_id)
            except (ConflictError, ConfigError) as exc:
                warning = str(exc)
            except (FileNotFoundError, MissingRecordError, PersistenceError) as exc:
                navigation_source = None
                warning = f"Source session is unavailable. Previous context is retained. {exc}"
        return_id = navigation_source.session_id if navigation_source else tree_root
        sides = (
            _side_session_nodes(
                await self.win.client.sessions.side_conversations(return_id, session.session_id)
            )
            if selection is not None
            or tree_root != session_state.root_id
            or navigation_source != session_state.source
            else session_state.side_sessions
        )
        tree = session_state.tree
        prepared_tree = (
            await self.win.client.stream.subscribe_agent_tree(tree_root)
            if tree is None or tree.root_session_id != tree_root
            else None
        )
        if self.win.state.closing or revision != session_state.revision:
            if prepared_tree is not None:
                prepared_tree.close()
            return False
        agents = (
            prepared_tree.initial_snapshot.nodes
            if prepared_tree is not None
            else tuple(session_state.nodes.values())
        )
        read_only = session.kind == "subagent"
        agent = next(
            (
                candidate
                for candidate in agents
                if candidate.session_id == session.session_id
                and candidate.delegation_id == session.delegation_id
            ),
            None,
        )
        if read_only and agent is None:
            if prepared_tree is not None:
                prepared_tree.close()
            raise PersistenceError(
                f"subagent session {session.session_id} is absent from Agent tree "
                f"{session.agent_root_session_id}"
            )
        try:
            async with session_state.surface_lock:
                if self.win.state.closing or revision != session_state.revision:
                    if prepared_tree is not None:
                        prepared_tree.close()
                    return False
                if selection is not None:
                    self.win.client.activate_observation(selection, source_history=progress)
                    if warning:
                        self.win.app.notify(warning, severity="warning", markup=False)
                session_state.side_sessions = sides
                await self.replace_agent_tree(
                    tree_root, prepared=prepared_tree, navigation_source=navigation_source
                )
                with self.win.app.batch_update():
                    conversation = self.win.app.query_one(ConversationView)
                    visible_session_id = session_state.visible_id
                    reusable_history = self.history.switch_history(session.session_id)
                    if (
                        reusable_history is not None
                        and reusable_history.anchor is not None
                        and reusable_history.anchor.history_epoch != session.history_epoch
                    ):
                        reusable_history = None
                    composer = self.win.app.query_one(Composer)
                    side_switch = bool(sides) and (
                        visible_session_id == return_id
                        or any(s.session_id == visible_session_id for s in sides)
                        or session_state.agent is not None
                        and session_state.agent.root_session_id == tree_root
                    )
                    if (
                        not session_state.read_only
                        and visible_session_id != session.session_id
                        and (
                            side_switch
                            or read_only
                            and visible_session_id == session.agent_root_session_id
                        )
                    ):
                        self.inputs.remember_composer(
                            visible_session_id, composer.draft_content, composer.context_element
                        )
                    if read_only and not session_state.read_only:
                        composer.load_input(InputContent())
                    elif not read_only and session_state.read_only:
                        returning_to_owner = (
                            session_state.agent is not None
                            and session_state.agent.root_session_id == session.session_id
                        )
                        await self.inputs.restore_input_draft(
                            session.session_id, retain=side_switch or returning_to_owner
                        )
                    elif (
                        not read_only
                        and visible_session_id != session.session_id
                        and selection is not None
                    ):
                        await self.inputs.restore_input_draft(
                            session.session_id, retain=side_switch
                        )
                    session_state.is_side = session.side_source_id is not None
                    session_state.read_only = read_only
                    session_state.agent = agent
                    composer.set_class(read_only, "read-only-session")
                    self.win.sync_session_navigation_panel(session.session_id)
                    if visible_session_id != session.session_id:
                        session_state.projection = None
                        self.win.state.interaction.pending = None
                        self.inputs.interactions.sync_interaction(None)
                    await conversation.load_transcript(
                        transcript,
                        hide_inherited=session.side_source_id is not None,
                        held_scroll_y=reusable_history.scroll_y if reusable_history else None,
                        reusable_history=reusable_history.state if reusable_history else None,
                        active_tools=projection.activity.tool_calls
                        if visible_session_id == session.session_id
                        and not all(is_terminal_tool(t) for t in projection.activity.tool_calls)
                        else (),
                    )
                    self.history.install_cursor(
                        snapshot,
                        retained_anchor,
                        retained_before_cursor,
                        retained_run_ids,
                        hide_inherited=conversation.hide_inherited,
                    )
                    self.win.app.query_one(QueuedInputPanel).set_inputs(
                        () if read_only else snapshot.queued_inputs,
                        waiting=session.active_run_id is not None,
                    )
                    await self.restore_projection(
                        projection,
                        active_stream_tail=active_stream_tail,
                    )
                    conversation.sync_agents(agents)
                    self.win.show_session_status(loaded)
                    if read_only:
                        composer.disabled = True
                        composer.set_subagent_placeholder()
                    else:
                        self.win.state.status.reasoning = loaded.reasoning_state
                        if loaded.reasoning_state is None:
                            self.win.app.query_one(StatusLine).indicator.set_reasoning(None)
                        else:
                            self.win.apply_reasoning_state(loaded.reasoning_state)
                        self.win.sync_composer_placeholder()
                        self.inputs.interactions.sync_input_state(
                            self.win.state.interaction.pending, focus=True
                        )
                self.replace_observation(subscription)
        finally:
            if prepared_tree is not None and prepared_tree is not session_state.tree:
                prepared_tree.close()
        return True

    async def replace_agent_tree(
        self,
        root_session_id: str | None,
        *,
        prepared: WindowTree | None = None,
        navigation_source: SessionView | None = None,
    ) -> tuple[AgentTreeNode, ...]:
        session_state = self.win.state.session
        session_state.tree_revision += 1
        revision = session_state.tree_revision
        session_state.root_id = root_session_id
        session_state.source = navigation_source
        previous = session_state.tree
        if previous is not None and previous.root_session_id == root_session_id:
            if prepared is not None and prepared is not previous:
                prepared.close()
            self.win.sync_session_navigation_panel()
            return tuple(session_state.nodes.values())
        if previous is not None:
            previous.close()
        session_state.tree = None
        session_state.nodes.clear()
        session_state.root_status = "idle"
        if root_session_id is None:
            session_state.side_sessions = ()
            self.win.sync_session_navigation_panel()
            return ()
        subscription = prepared or await self.win.client.stream.subscribe_agent_tree(
            root_session_id
        )
        if subscription is None:
            self.win.sync_session_navigation_panel()
            return ()
        if self.win.state.closing or revision != session_state.tree_revision:
            subscription.close()
            return ()
        session_state.tree = subscription
        snapshot = subscription.initial_snapshot
        session_state.nodes = {node.delegation_id: node for node in snapshot.nodes}
        self.win.sync_session_navigation_panel()

        _worker: Worker[None] = self.win.app.run_worker(
            partial(self.consume_agent_tree, subscription),
            name=f"agent-tree-{root_session_id}",
            group="agent-tree",
            exclusive=True,
        )
        return tuple(session_state.nodes.values())

    async def consume_agent_tree(self, subscription: WindowTree) -> None:
        session_state = self.win.state.session
        try:
            async for snapshot in subscription:
                if self.win.state.closing or session_state.tree is not subscription:
                    return
                nodes = snapshot.nodes
                if nodes == tuple(session_state.nodes.values()):
                    continue
                previous_interactions = {
                    key: node.pending_interactions
                    for key, node in session_state.nodes.items()
                    if node.pending_interactions
                }
                session_state.nodes = {node.delegation_id: node for node in nodes}
                if previous_interactions != {
                    node.delegation_id: node.pending_interactions
                    for node in nodes
                    if node.pending_interactions
                }:
                    self.inputs.interactions.request_agent_interactions()
                async with session_state.surface_lock:
                    if session_state.tree is subscription and self.win.surface_available():
                        self.win.app.query_one(ConversationView).sync_agents(nodes)
                        visible_agent = session_state.agent
                        if visible_agent is not None:
                            updated_agent = session_state.nodes.get(visible_agent.delegation_id)
                            if updated_agent is not None:
                                session_state.agent = updated_agent
                                self.win.app.query_one(StatusLine).indicator.set_subagent(
                                    _subagent_task_status(updated_agent)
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
            conversation = self.win.app.query_one(ConversationView)
            previous_activity = projection.activity.activity
            for event in batch.events:
                if event.kind == "session_title":
                    if (
                        session_state.agent is None
                        and event.payload["title"] != session_state.title
                    ):
                        session_state.title = event.payload["title"]
                        self.win.app.query_one(BrandHeader).set_context(
                            session_title=session_state.title
                        )
                    continue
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
            self.win.app.query_one(StatusLine).indicator.set_activity("idle")
        else:
            self.win.sync_activity(projection.activity)

    async def restore_projection(
        self,
        projection: SessionProjection,
        *,
        active_stream_tail: tuple[str, str],
    ) -> None:
        self.win.state.session.projection = projection
        self.win.sync_activity(projection.activity)
        if self.win.state.session.read_only:
            self.win.state.interaction.pending = None
            self.inputs.interactions.sync_interaction(None)
        else:
            self.inputs.interactions.refresh_interaction(
                refresh_agents=any(
                    node.pending_interactions for node in self.win.state.session.nodes.values()
                )
            )
        conversation = self.win.app.query_one(ConversationView)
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
        self.win.app.query_one(ConversationView).show_harness_messages = enabled
        session_id = self.win.state.session.visible_id
        if session_id is not None:
            await self.show_observed_session(session_id)
        return True

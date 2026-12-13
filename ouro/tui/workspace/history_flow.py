import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field, replace

from textual.worker import Worker

from ouro.config.models import AvailableModel
from ouro.kernel.message import MessageRecord
from ouro.tui.runtime.models import (
    SessionHistoryAnchor,
    SessionHistoryWindow,
    SessionObservationSnapshot,
)
from ouro.tui.runtime.state import HistoryLoadRequest, LatestRunner
from ouro.tui.runtime.status import project_run_presentations
from ouro.tui.runtime.stream import (
    SessionProjection,
)
from ouro.tui.ui.widgets import StatusLine
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import (
    ConversationHistory,
    MessageSourceRequested,
    ToolNavigationRequested,
)
from ouro.tui.workspace.conversation.history_models import ConversationHistoryState, TranscriptEntry
from ouro.tui.workspace.conversation.markdown_stream import AssistantMarkdownStream
from ouro.tui.workspace.conversation.tools import is_terminal_tool
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.navigation import SessionNavigationPanel
from ouro.tui.workspace.window import CachedSessionHistory, Window

_SESSION_SWITCH_DEBOUNCE_SECONDS = 0.1


_SESSION_HISTORY_CACHE_SIZE = 3


@dataclass(eq=False, repr=False)
class HistoryFlow:
    win: Window
    refresh_options: Callable[[str], None]
    open_node: Callable[[str], Awaitable[None]]
    new_session: Callable[[], Coroutine[None, None, None]]
    node_runner: LatestRunner[None] = field(init=False)
    runner: LatestRunner[None] = field(init=False)

    def __post_init__(self) -> None:
        self.runner = LatestRunner(self.load_earlier_history)
        self.node_runner = LatestRunner(self.switch_session_nodes)

    def remember_session_history(
        self,
        session_id: str,
        state: ConversationHistoryState | None,
    ) -> None:
        """Retain recent inactive history without duplicating the active buffer."""

        self.win.state.history.sessions.pop(session_id, None)
        if state is None and self.win.state.history.anchor is None:
            return
        self.win.state.history.sessions[session_id] = CachedSessionHistory(
            state,
            self.win.state.history.anchor,
            self.win.state.history.snapshot_sequence,
            self.win.state.history.show_harness_messages,
            frozenset(self.win.state.history.run_ids),
            self.win.state.history.next_before_seq,
        )
        while len(self.win.state.history.sessions) > _SESSION_HISTORY_CACHE_SIZE:
            removed, _state = self.win.state.history.sessions.popitem(last=False)
            self.win.state.history.scroll_offsets.pop(removed, None)

    async def prepare_retained_history(
        self, snapshot: SessionObservationSnapshot, revision: int
    ) -> tuple[
        SessionObservationSnapshot, tuple[TranscriptEntry, ...], SessionHistoryAnchor | None
    ]:
        """Read only a missing gap, then reuse the canonical presentation prefix."""
        history = self.win.state.history
        session = snapshot.session
        cached = history.sessions.get(session.session_id)
        entries: Sequence[TranscriptEntry]
        if self.win.state.session.visible_id == session.session_id:
            entries = self.win.app.query_one(ConversationHistory).entries
            anchor = history.anchor
            through = history.snapshot_sequence
            harness = history.show_harness_messages
        elif cached is not None:
            entries = cached.state.entries if cached.state is not None else ()
            anchor = cached.anchor
            through = cached.snapshot_sequence
            harness = cached.show_harness_messages
        else:
            return snapshot, (), None
        if (
            anchor is None
            or anchor.history_epoch != session.history_epoch
            or harness != self.win.state.display.preferences.show_harness_messages
            or not snapshot.messages
        ):
            return snapshot, (), None
        first_sequence = snapshot.messages[0].seq
        before = snapshot.next_before_seq
        if before is not None and first_sequence > through + 1:
            pages = [snapshot.messages]
            runs = {run.run_id: run for run in snapshot.runs}
            compactions = {item.compaction_id: item for item in snapshot.compactions}
            while before is not None and first_sequence > through + 1:
                window = await self.win.client.sessions.history_window(
                    session.session_id, before=before, history_epoch=session.history_epoch
                )
                if self.win.state.closing or revision != self.win.state.session.revision:
                    return snapshot, (), None
                if window.history_epoch != session.history_epoch:
                    return snapshot, (), None
                pages.append(window.messages)
                if window.messages:
                    first_sequence = window.messages[0].seq
                for run in window.runs:
                    runs.setdefault(run.run_id, run)
                for item in window.compactions:
                    compactions.setdefault(item.compaction_id, item)
                before = window.next_before_seq
            snapshot = replace(
                snapshot,
                messages=tuple(message for page in reversed(pages) for message in page),
                runs=tuple(runs.values()),
                compactions=tuple(compactions.values()),
                next_before_seq=before,
            )
        if anchor.first_sequence >= first_sequence:
            return snapshot, (), None
        newer_run_ids = {message.run_id for message in snapshot.messages}
        newer_run_ids.add(session.active_run_id)
        prefix = tuple(
            entry
            for entry in entries
            if entry.source_sequence is not None
            and entry.source_sequence < first_sequence
            and (entry.kind != "run" or entry.run_id not in newer_run_ids)
        )
        return snapshot, prefix, anchor

    def remember_visible_session_history(self) -> None:
        session_id = self.win.state.session.visible_id
        if session_id is None:
            return
        conversation = self.win.app.query_one(ConversationView)
        held_scroll_y = conversation.held_scroll_y()
        if held_scroll_y is None:
            self.win.state.history.scroll_offsets.pop(session_id, None)
        else:
            self.win.state.history.scroll_offsets[session_id] = held_scroll_y
        self.remember_session_history(session_id, conversation.take_history_state())

    def navigate_to(self, target: str) -> None:
        """Scroll the conversation to the target identified by the /navigate argument."""
        if target != "bottom" and self.win.state.history.next_before_seq is not None:
            self.request_earlier_history(all_pages=True, navigate_to=target)
            return
        conversation = self.win.app.query_one(ConversationView)
        if target == "top":
            conversation.release_anchor()
            conversation.scroll_home(animate=False)
        elif target == "bottom":
            self.cancel_history_navigation()
            conversation.anchor()
        elif target.startswith("#") and target[1:].isdigit():
            index = int(target[1:]) - 1
            conversation.scroll_to_user_turn(index)

    def on_conversation_view_history_top_reached(
        self, message: ConversationView.HistoryTopReached
    ) -> None:
        message.stop()
        self.request_earlier_history()

    def request_earlier_history(
        self, *, all_pages: bool = False, navigate_to: str | None = None
    ) -> asyncio.Task[None] | None:
        history = self.win.state.history
        if history.next_before_seq is None:
            return None
        request = history.request
        if request is not None and request.revision == self.win.state.session.revision:
            request.all_pages |= all_pages
            if navigate_to is not None:
                request.navigate_to = navigate_to
        else:
            history.request = HistoryLoadRequest(
                self.win.state.session.revision, all_pages, navigate_to
            )
            history.load_failed = False
        return self.runner.request()

    @property
    def history_loading(self) -> bool:
        return self.win.state.history.request is not None

    def cancel_history_navigation(self) -> None:
        if self.win.state.history.request is not None:
            self.win.state.history.request.all_pages = False
            self.win.state.history.request.navigate_to = None

    async def load_earlier_history(self) -> None:
        session_state = self.win.state.session
        history = self.win.state.history
        request = history.request
        if request is None:
            return
        revision = request.revision
        try:
            while (
                history.request is request
                and revision == session_state.revision
                and history.next_before_seq is not None
            ):
                if not await self.prepend_history_window(revision):
                    return
                await self.win.app.query_one(ConversationHistory).wait_until_rendered()
                await self.win.app.screen.wait_for_refresh()
                if history.request is not request or revision != session_state.revision:
                    return
                if request.navigate_to == "previous":
                    if self.win.app.query_one(ConversationView).scroll_to_previous_turn(
                        by_run=session_state.read_only
                    ):
                        request.navigate_to = None
                        break
                    continue
                if not request.all_pages:
                    break
            if (
                history.request is request
                and revision == session_state.revision
                and history.next_before_seq is None
            ):
                await self.win.app.screen.wait_for_refresh()
                if history.request is not request or revision != session_state.revision:
                    return
                if request.navigate_to is not None:
                    self.navigate_to(request.navigate_to)
                composer = self.win.app.query_one(Composer)
                command_context = composer.command_context()
                if command_context is not None:
                    self.refresh_options(command_context[0])
        except Exception:  # noqa: BLE001 - page failures leave the current view usable.
            if history.request is request and revision == session_state.revision:
                history.load_failed = True
                self.win.app.notify(
                    "Could not load earlier messages. Reopen the conversation to try again.",
                    severity="error",
                    markup=False,
                )
        finally:
            if history.request is request:
                history.request = None

    async def prepend_history_window(self, revision: int) -> bool:
        session_state = self.win.state.session
        history = self.win.state.history
        projection = session_state.projection
        cursor = history.next_before_seq
        if projection is None or cursor is None:
            return False
        conversation = self.win.app.query_one(ConversationView)
        hide_inherited = conversation.hide_inherited
        window = await self.win.client.sessions.history_window(
            projection.session_id, before=cursor, history_epoch=projection.history_epoch
        )
        if window.history_epoch != projection.history_epoch:
            return False
        transcript = await asyncio.to_thread(
            self.prepare_history_window,
            window,
            frozenset(history.run_ids) | conversation.presented_run_ids,
            self.win.state.status.models,
            hide_inherited=hide_inherited,
            show_harness_messages=self.win.state.display.preferences.show_harness_messages,
        )
        async with session_state.surface_lock:
            if (
                self.win.state.closing
                or revision != session_state.revision
                or projection is not session_state.projection
                or cursor != history.next_before_seq
            ):
                return False
            conversation.prepend_transcript(transcript)
            history.anchor = (
                _history_anchor(window.history_epoch, window.messages) or history.anchor
            )
            history.next_before_seq = _transcript_before_cursor(
                window.messages, window.next_before_seq, hide_inherited=hide_inherited
            )
            history.run_ids.update(run.run_id for run in window.runs)
        return True

    @staticmethod
    def prepare_history_window(
        window: SessionHistoryWindow,
        newer_run_ids: frozenset[str],
        models: tuple[AvailableModel, ...],
        *,
        hide_inherited: bool = False,
        show_harness_messages: bool = False,
    ) -> tuple[TranscriptEntry, ...]:
        presentations = project_run_presentations(
            (run for run in window.runs if run.kind == "agent"), window.messages, models=models
        )
        entries = project_transcript_entries(
            window.messages,
            window.compactions,
            presentations,
            show_harness_messages=show_harness_messages,
            hide_inherited=hide_inherited,
        )
        return tuple(
            entry for entry in entries if entry.kind != "run" or entry.run_id not in newer_run_ids
        )

    def install_cursor(
        self,
        snapshot: SessionObservationSnapshot,
        retained_anchor: SessionHistoryAnchor | None,
        retained_before_cursor: int | None,
        retained_run_ids: frozenset[str],
        *,
        hide_inherited: bool,
    ) -> None:
        history = self.win.state.history
        history.anchor = retained_anchor or _history_anchor(
            snapshot.session.history_epoch, snapshot.messages
        )
        history.snapshot_sequence = snapshot.messages[-1].seq if snapshot.messages else 0
        history.show_harness_messages = self.win.state.display.preferences.show_harness_messages
        history.next_before_seq = (
            retained_before_cursor
            if retained_anchor is not None
            else _transcript_before_cursor(
                snapshot.messages,
                snapshot.next_before_seq,
                hide_inherited=hide_inherited,
            )
        )
        history.run_ids = {
            message.run_id for message in snapshot.messages if message.run_id is not None
        } | retained_run_ids
        history.request = None
        history.load_failed = False

    @staticmethod
    def prepare_loaded_session(
        snapshot: SessionObservationSnapshot,
        models: tuple[AvailableModel, ...],
        *,
        show_harness_messages: bool = False,
    ) -> tuple[
        SessionProjection,
        tuple[TranscriptEntry, ...],
        tuple[str, str],
    ]:
        """Build persisted projections without occupying Textual's event loop."""

        projection = SessionProjection(snapshot)
        tools = tuple(tool for tool in projection.activity.tool_calls if tool.name)
        terminal_tools = all(is_terminal_tool(tool) for tool in tools)
        presentations = project_run_presentations(
            (run for run in snapshot.runs if run.kind == "agent"),
            snapshot.messages,
            models=models,
        )
        entries = project_transcript_entries(
            snapshot.messages,
            snapshot.compactions,
            presentations,
            mutable_tool_call_keys=frozenset(
                (projection.activity.run_id, tool.batch_id, tool.id)
                for tool in tools
                if not terminal_tools
            ),
            show_harness_messages=show_harness_messages,
            hide_inherited=snapshot.session.side_source_id is not None,
        )
        prepared = list(entries)
        if tools and terminal_tools:
            historical_tools = {
                (entry.run_id, entry.tool.batch_id, entry.tool.id)
                for entry in entries
                if entry.tool is not None
            }
            prepared.extend(
                TranscriptEntry(kind="tool", run_id=projection.activity.run_id, tool=tool)
                for tool in tools
                if (projection.activity.run_id, tool.batch_id, tool.id) not in historical_tools
            )

        reasoning = projection.reasoning_text
        answer = projection.assistant_text
        stream = AssistantMarkdownStream()
        blocks, _ = stream.append(answer)
        if tools and not terminal_tools:
            blocks += stream.close()
            answer = ""
        else:
            answer = stream.tail
        if blocks or (tools and not terminal_tools):
            if reasoning:
                prepared.append(
                    TranscriptEntry(
                        kind="assistant",
                        run_id=projection.activity.run_id,
                        reasoning=reasoning,
                        reasoning_seconds=projection.reasoning_duration_seconds,
                    )
                )
                reasoning = ""
            prepared.extend(
                TranscriptEntry(kind="assistant", run_id=projection.activity.run_id, text=block)
                for block in blocks
            )
        return projection, tuple(prepared), (reasoning, answer)

    def action_new_session(self) -> None:
        menu = self.win.active_navigation_menu()
        if menu is None and len(self.win.app.screen_stack) > 1:
            return
        if menu is not None:
            menu.dismiss(None)
        self.end_navigation()
        _worker: Worker[None] = self.win.app.run_worker(
            self.new_session, exclusive=True, group="navigation"
        )

    def on_session_navigation_panel_navigation_requested(
        self,
        message: SessionNavigationPanel.NavigationRequested,
    ) -> None:
        message.stop()
        self.navigate_to_session_node(message.session_id)

    def on_message_source_requested(self, message: MessageSourceRequested) -> None:
        session_state = self.win.state.session
        message.stop()
        delegation_id = message.source.child_delegation_id
        if delegation_id is None:
            if session_state.agent is not None:
                self.navigate_to_session_node(session_state.agent.parent_session_id)
            return
        agent = session_state.nodes.get(delegation_id)
        if agent is None or agent.parent_session_id != session_state.visible_id:
            self.win.app.notify("This subagent conversation is unavailable.", severity="warning")
            return
        self.navigate_to_session_node(agent.session_id)

    def navigate_to_session_node(self, session_id: str) -> None:
        if (
            self.win.state.closing
            or len(self.win.app.screen_stack) > 1
            or not self.win.app.query(SessionNavigationPanel)
        ):
            return
        panel = self.win.app.query_one(SessionNavigationPanel)
        if not panel.display:
            return
        panel.begin_navigation()
        target = panel.select_session(session_id)
        if target is None and any(
            node.session_id == session_id for node in self.win.state.session.nodes.values()
        ):
            # A side conversation can open its hidden subagent from the transcript.
            target = session_id
        self.request_session_switch(target)

    def navigate_session_node(self, offset: int) -> None:
        if (
            self.win.state.closing
            or len(self.win.app.screen_stack) > 1
            or not self.win.app.query(SessionNavigationPanel)
        ):
            return
        panel = self.win.app.query_one(SessionNavigationPanel)
        if not panel.display:
            return
        if not self.node_runner.running:
            panel.end_navigation()
        panel.begin_navigation()
        self.request_session_switch(panel.select_relative(offset))

    def request_session_switch(self, target_session_id: str | None) -> None:
        session_state = self.win.state.session
        if target_session_id is None or (
            not self.node_runner.running and target_session_id == session_state.visible_id
        ):
            if not self.node_runner.running:
                self.win.app.query_one(SessionNavigationPanel).end_navigation()
            return
        if target_session_id == session_state.switching_to:
            return
        session_state.revision += 1
        session_state.switching_to = target_session_id
        busy = self.node_runner.running
        self.node_runner.request()
        if not busy:
            self.win.start(self.node_runner.wait, exclusive=True, group="navigation")

    def end_navigation(self) -> None:
        if self.node_runner.running:
            self.node_runner.cancel()
        self._finish_navigation()

    def _finish_navigation(self) -> None:
        self.win.state.session.switching_to = None
        if self.win.app.query(SessionNavigationPanel):
            panel = self.win.app.query_one(SessionNavigationPanel)
            panel.set_current_session(self.win.state.session.visible_id)
            panel.end_navigation()

    async def switch_session_nodes(self) -> None:
        session_state = self.win.state.session
        revision = self.node_runner.revision
        target = session_state.switching_to
        if target is None:
            return
        try:
            await asyncio.sleep(_SESSION_SWITCH_DEBOUNCE_SECONDS)
            if revision != self.node_runner.revision:
                return
            if target == session_state.visible_id:
                if session_state.projection is not None:
                    self.win.sync_activity(session_state.projection.activity)
                return
            self.win.app.query_one(StatusLine).indicator.set_activity("loading_session")
            await self.open_node(target)
        except Exception as exc:
            if revision == self.node_runner.revision and self.win.surface_available():
                self.win.notify_error("Could not open the conversation", exc)
        finally:
            if revision == self.node_runner.revision:
                self._finish_navigation()

    def action_conversation_top(self) -> None:
        self.navigate_to("top")

    def action_conversation_bottom(self) -> None:
        self.navigate_to("bottom")

    def action_previous_user_message(self) -> None:
        self.cancel_history_navigation()
        conversation = self.win.app.query_one(ConversationView)
        if not conversation.scroll_to_previous_turn(by_run=self.win.state.session.read_only):
            conversation.release_anchor()
            self.request_earlier_history(navigate_to="previous")

    def action_next_user_message(self) -> None:
        self.cancel_history_navigation()
        self.win.app.query_one(ConversationView).scroll_to_next_turn(
            by_run=self.win.state.session.read_only
        )

    async def on_tool_navigation_requested(
        self,
        message: ToolNavigationRequested,
    ) -> None:
        message.stop()
        parent_session_id = self.win.state.session.visible_id
        if parent_session_id is None:
            return
        try:
            agent = await self.win.client.sessions.resolve_agent_navigation(
                parent_session_id,
                message.parent_run_id,
                message.parent_tool_call_id,
                message.parent_batch_id,
            )
            if agent is None:
                self.win.app.notify(
                    "This subagent conversation is unavailable.",
                    severity="warning",
                )
                return
            self.navigate_to_session_node(agent.session_id)
        except Exception as exc:  # noqa: BLE001 - navigation failures are user-visible.
            self.win.notify_error("Could not open the subagent conversation", exc)


def _transcript_before_cursor(
    messages: tuple[MessageRecord, ...], before_cursor: int | None, *, hide_inherited: bool
) -> int | None:
    if hide_inherited and messages and "source_message_id" in messages[0].meta:
        return None
    return before_cursor


def _history_anchor(
    history_epoch: int, messages: tuple[MessageRecord, ...]
) -> SessionHistoryAnchor | None:
    if not messages or messages[0].seq < 1:
        return None
    return SessionHistoryAnchor(history_epoch=history_epoch, first_sequence=messages[0].seq)

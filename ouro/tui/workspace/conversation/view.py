"""Conversation surface, transcript selection and scroll coordination."""

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime

from textual import work
from textual.app import ComposeResult
from textual.containers import Vertical

from ouro.kernel.message import MessageRecord
from ouro.tui.runtime.models import AgentTreeNode, RuntimeToolCallActivity
from ouro.tui.runtime.status import RunPresentation
from ouro.tui.terminal.rendering import RangeSelectionOnly
from ouro.tui.workspace.conversation.buffer import HistoryBuffer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.history_models import TranscriptEntry
from ouro.tui.workspace.conversation.reasoning import ReasoningLabel
from ouro.tui.workspace.conversation.tools import (
    ToolActivityRow,
    _tool_activity_text,
    is_terminal_tool,
)
from ouro.tui.workspace.conversation.transcript import (
    blocks,
    project_transcript_entries,
    tool_outcome,
)
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.viewport import TranscriptViewport


class _ConversationTranscript(RangeSelectionOnly, Vertical):
    """Own transcript layout without turning triple-click into select-all."""


class ConversationView(TranscriptViewport):
    def __init__(
        self,
        *,
        reasoning_expanded: bool = True,
        welcome_state_changed: Callable[[bool], None] | None = None,
        show_harness_messages: bool = False,
        collapse_traces: bool = True,
    ) -> None:
        super().__init__(
            ConversationHistory(
                _tool_activity_text,
                reasoning_expanded=reasoning_expanded,
                collapse_traces=collapse_traces,
            )
        )
        self._reasoning_expanded = reasoning_expanded
        self.show_harness_messages = show_harness_messages
        self.hide_inherited = False
        self._welcome_state_changed = welcome_state_changed
        self._live_turn = AssistantTurn(reasoning_expanded=reasoning_expanded)
        self._live_turn.display = False
        self._transcript = _ConversationTranscript(
            self._history,
            self._live_turn,
            id="conversation-transcript",
        )
        self._showing_welcome: bool | None = None

        self._assistant: AssistantTurn | None = None
        self._tools: dict[str, ToolActivityRow] = {}
        self._current_run_id: str | None = None

    def compose(self) -> ComposeResult:
        yield self._transcript

    def prepend_transcript(self, entries: tuple[TranscriptEntry, ...]) -> None:
        self._history.prepend(entries)

    async def show_welcome(self) -> None:
        self.hide_inherited = False
        await self._clear_live_transcript()
        self._history.replace(())
        self.set_welcome_mode(True)
        self._assistant = None
        self._tools.clear()
        self._current_run_id = None
        self.anchor()

    @property
    def showing_welcome(self) -> bool:
        return self._showing_welcome is True

    def set_welcome_mode(self, showing: bool) -> None:
        if self._showing_welcome == showing:
            return
        self._showing_welcome = showing
        if self._welcome_state_changed is not None:
            self._welcome_state_changed(showing)

    async def set_reasoning_expanded(self, expanded: bool) -> None:
        revision = self._history.buffer.revision
        self._reasoning_expanded = expanded
        if self._assistant is not None:
            self._assistant.set_reasoning_expanded(expanded)
        delta = await self._history.set_reasoning_expanded(
            expanded, above_line=round(self.scroll_y)
        )
        with self.app.batch_update():
            if delta and revision == self._history.buffer.revision and not self._follow_tail:
                self.scroll_to(y=max(0.0, self.scroll_y + delta), animate=False, immediate=True)

    def on_reasoning_label_toggle_requested(
        self,
        message: ReasoningLabel.ToggleRequested,
    ) -> None:
        turn = self._assistant
        if turn is not None:
            with self.app.batch_update():
                expanding = not turn.reasoning_expanded
                if expanding:
                    self.release_anchor()
                turn.set_reasoning_expanded(expanding)
        message.stop()

    def on_conversation_history_toggle_reasoning_requested(
        self,
        message: ConversationHistory.ToggleReasoningRequested,
    ) -> None:
        self._toggle_reasoning(message.entry_index)
        message.stop()

    @work(exclusive=True, group="history-disclosure")
    async def _toggle_reasoning(self, entry_index: int) -> None:
        if not self._history.buffer.is_reasoning_expanded(entry_index):
            self.release_anchor()
        await self._history.toggle_reasoning(entry_index)

    def on_conversation_history_toggle_trace_requested(
        self,
        message: ConversationHistory.ToggleTraceRequested,
    ) -> None:
        self._toggle_trace(message.entry_index)
        message.stop()

    @work(exclusive=True, group="history-disclosure")
    async def _toggle_trace(self, entry_index: int) -> None:
        scroll_y = self.scroll_y
        revision = self._history.buffer.revision
        delta = await self._history.toggle_trace(entry_index)
        if revision == self._history.buffer.revision and self.scroll_y == scroll_y:
            with self.app.batch_update():
                self._restore_scroll_y(scroll_y + delta)

    async def set_collapse_traces(self, collapsed: bool) -> None:
        revision = self._history.buffer.revision
        delta = await self._history.set_collapse_traces(collapsed, above_line=round(self.scroll_y))
        with self.app.batch_update():
            if revision == self._history.buffer.revision and not self._follow_tail:
                self._restore_scroll_y(self.scroll_y + delta)

    def take_history_state(self) -> HistoryBuffer | None:
        """Detach the persisted transcript; live Run widgets are reconstructed."""

        return self._history.take_state()

    async def load_transcript(
        self,
        transcript: tuple[TranscriptEntry, ...],
        *,
        hide_inherited: bool = False,
        held_scroll_y: float | None = None,
        reusable_history: HistoryBuffer | None = None,
        active_tools: tuple[RuntimeToolCallActivity, ...] = (),
    ) -> None:
        """Commit the transcript, leaving cold layout to the first measured frame."""
        self.set_welcome_mode(False)
        self.hide_inherited = hide_inherited
        self.anchor()
        active_positions = {(t.run_id, t.batch_id, t.index) for t in active_tools}
        streaming_positions = {(t.run_id, t.turn_id, t.index) for t in active_tools if t.turn_id}
        self._tools = {
            key: row
            for key, row in self._tools.items()
            if (row.run_id, row.tool.batch_id, row.tool.index) in active_positions
            or (
                row.tool.status == "streaming"
                and (row.run_id, row.tool.batch_id, row.tool.index) in streaming_positions
            )
        }
        removed = await self._clear_live_transcript(retained_tools=tuple(self._tools.values()))
        self._current_run_id = None

        if not transcript:
            self._history.replace(())
            self.anchor()
            return

        await self._history.load(transcript, reusable_state=reusable_history, wait_for_render=False)
        # Publish the replacement for live rows in the same batch as their removal.
        # A restored buffer already has geometry and can render without a resize.
        if removed and self._history.buffer is reusable_history:
            await self._wait_for_replacement()
        if held_scroll_y is None:
            self.anchor()
        else:
            self._restore_scroll_y(held_scroll_y)

    async def _clear_live_transcript(
        self, *, retained_tools: tuple[ToolActivityRow, ...] = ()
    ) -> bool:
        visible_turn = self._live_turn.display
        self._assistant = None
        self._live_turn.reset(reasoning_expanded=self._reasoning_expanded)
        live_children = tuple(
            child
            for child in self._transcript.children
            if child is not self._history
            and child is not self._live_turn
            and child not in retained_tools
        )
        if live_children:
            # DOM teardown owns the message tasks; cancelling a renderer must
            # not propagate into those tasks while they unmount their children.
            await asyncio.shield(self._transcript.remove_children(live_children))
        return visible_turn or bool(live_children)

    async def _wait_for_replacement(self) -> None:
        try:
            await self._history.wait_until_rendered()
        except RuntimeError:
            # The renderer already notified the user. Keep the observation alive.
            if not self._history.renderer.render_failed:
                raise

    def user_turn_summaries(self) -> tuple[str, ...]:
        return self._history.buffer.user_turns

    @property
    def presented_run_ids(self) -> frozenset[str]:
        return self._history.buffer.presented_run_ids

    async def _dismiss_welcome(self) -> None:
        """Transition from the empty welcome layout to the conversation layout."""
        if self._showing_welcome:
            self.set_welcome_mode(False)

    async def add_user(self, text: str, *, created_at: datetime | None = None) -> None:
        await self._dismiss_welcome()
        await self.finish_assistant()
        self._history.append(
            TranscriptEntry(
                kind="user",
                text=text,
                created_at=created_at or datetime.now().astimezone(),
            )
        )

    async def add_input_message(self, message: MessageRecord) -> None:
        """Append a committed input with the same role and layout as restored history."""
        entries = project_transcript_entries(
            (message,),
            show_harness_messages=self.show_harness_messages,
            hide_inherited=self.hide_inherited,
        )
        if entries:
            await self._dismiss_welcome()
            await self.finish_assistant()
            self._history.append_many(entries)

    async def append_assistant(self, text: str) -> None:
        await self._dismiss_welcome()
        turn = self._ensure_turn()
        blocks = await turn.feed(text)
        if not turn.display:
            turn.display = True
        await self._freeze_blocks(turn, blocks)
        turn.commit_frozen_blocks()

    async def append_reasoning(
        self,
        text: str,
        *,
        started_at: datetime | None = None,
    ) -> None:
        await self._dismiss_welcome()
        if self._assistant is not None and self._assistant.has_text:
            await self.finish_assistant()
        turn = self._ensure_turn()
        await turn.append_reasoning(text, started_at=started_at)
        if not turn.display:
            turn.display = True

    def _ensure_turn(self) -> AssistantTurn:
        if self._assistant is None:
            self._live_turn.reset(
                run_id=self._current_run_id,
                after_tool=self._history_ends_with_tool,
                reasoning_expanded=self._reasoning_expanded,
            )
            self._assistant = self._live_turn
        return self._assistant

    async def _freeze_blocks(
        self, turn: AssistantTurn, blocks: Iterable[str], *, final: bool = False
    ) -> None:
        """Transfer live content only when its replacement is ready to display."""
        materialized = tuple(block for block in blocks if block.strip())
        if not materialized and not final:
            return
        if turn.reasoning_pending:
            reasoning = turn.reasoning.text
            if reasoning:
                self._history.append(
                    TranscriptEntry(
                        kind="assistant",
                        reasoning=reasoning,
                        reasoning_seconds=turn.reasoning.duration_seconds,
                        run_id=turn.run_id,
                    ),
                    reasoning_expanded=turn.reasoning_expanded,
                    reasoning_layout=await turn.reasoning.completed_layout(),
                )
        self._history.append_many(
            TranscriptEntry(kind="assistant", text=block, run_id=turn.run_id)
            for block in materialized
        )
        await self._wait_for_replacement()
        if turn.reasoning_pending:
            turn.take_reasoning()

    async def finish_assistant(self) -> None:
        """Freeze the live round into the immutable history."""
        turn = self._assistant
        if turn is None:
            return
        await self._freeze_blocks(turn, await turn.close(), final=True)
        self._assistant = None
        turn.reset(reasoning_expanded=self._reasoning_expanded)

    @property
    def _history_ends_with_tool(self) -> bool:
        return self._history.buffer.last_entry_kind == "tool"

    def finish_reasoning(self, duration_seconds: float | None = None) -> None:
        if self._assistant is not None:
            self._assistant.finish_reasoning(duration_seconds)

    def begin_model_request(self, *, run_id: str | None) -> None:
        self._current_run_id = run_id

    async def sync_run_summary(self, run: RunPresentation) -> None:
        if run.duration_seconds is None:
            return
        if self._assistant is not None and self._assistant.run_id == run.run_id:
            await self.finish_assistant()
        if self._history.update_run(run):
            return
        await self._dismiss_welcome()
        self._history.append(TranscriptEntry(kind="run", run_id=run.run_id, run=run))

    async def sync_tools(self, tools: tuple[RuntimeToolCallActivity, ...]) -> None:
        """Reconcile the complete current tool batch, including an empty snapshot."""
        tools = tuple(tool for tool in tools if tool.name)
        if not tools and not self._tools:
            return
        historical_tool_ids = self._history.update_tools(
            tools,
            run_id=self._current_run_id,
        )
        self._adopt_streaming_tool_rows(tools)
        current_tools = {tool.id: tool for tool in tools}
        retired = tuple(
            row
            for identity, row in self._tools.items()
            if (tool := current_tools.get(identity)) is None
            or row.run_id != self._current_run_id
            or row.tool.batch_id != tool.batch_id
        )
        if retired:
            await self._retire_tools(retired)
        if not tools:
            return
        await self._dismiss_welcome()
        has_new_tool = any(
            tool.id not in historical_tool_ids and tool.id not in self._tools for tool in tools
        )
        if has_new_tool:
            await self.finish_assistant()
        new_rows: list[ToolActivityRow] = []
        for tool in tools:
            if tool.id in historical_tool_ids:
                continue
            row = self._tools.get(tool.id)
            if row is None:
                row = ToolActivityRow(tool, run_id=self._current_run_id)
                self._tools[tool.id] = row
                new_rows.append(row)
            else:
                row.apply_tool(tool)
        if new_rows:
            await self._transcript.mount_all(new_rows, before=self._live_turn)

        # Freeze the whole batch together to preserve call order across out-of-order completion.
        if self._tools and all(is_terminal_tool(row.tool) for row in self._tools.values()):
            await self._retire_tools(tuple(self._tools.values()))

    async def _retire_tools(self, rows: tuple[ToolActivityRow, ...]) -> None:
        """Release live surfaces after their committed content is ready in history."""
        entries = tuple(
            TranscriptEntry(
                kind="tool",
                run_id=row.run_id,
                tool=row.tool
                if is_terminal_tool(row.tool)
                else replace(row.tool, status="unknown_outcome"),
                agent=row.agent,
            )
            for row in rows
            if row.tool.status != "streaming"
        )
        if entries:
            self._history.append_many(entries)
            await self._wait_for_replacement()
        for row in rows:
            del self._tools[row.tool_call_id]
        await asyncio.shield(self._transcript.remove_children(rows))

    async def apply_tool_result(self, message: MessageRecord) -> None:
        result = next(blocks(message, "tool_result"), None)
        if result is None:
            return
        batch_id = result.get("batch_id", message.turn_id)
        row = self._tools.get(result["tool_call_id"])
        if row is not None and (row.run_id != message.run_id or row.tool.batch_id != batch_id):
            row = None
        tool = (
            row.tool
            if row is not None
            else self._history.buffer.tool_activity(
                message.run_id,
                batch_id,
                result["tool_call_id"],
            )
        )
        if tool is not None:
            updated = tool_outcome(tool, result, message)
            if row is None:
                self._history.update_tools((updated,), run_id=message.run_id)
            else:
                await self.sync_tools(
                    tuple(updated if item is row else item.tool for item in self._tools.values())
                )

    def _adopt_streaming_tool_rows(
        self,
        tools: tuple[RuntimeToolCallActivity, ...],
    ) -> None:
        """Re-key provisional stream rows when canonical tool ids arrive."""

        provisional_by_index = {
            row.tool.index: tool_call_id
            for tool_call_id, row in self._tools.items()
            if row.tool.status == "streaming" and row.run_id == self._current_run_id
        }
        for tool in tools:
            if tool.id in self._tools:
                current = self._tools[tool.id]
                if current.tool.status == "streaming" and current.run_id == self._current_run_id:
                    current.apply_tool(tool)
                continue
            provisional_id = provisional_by_index.get(tool.index)
            if provisional_id is None:
                continue
            row = self._tools.pop(provisional_id)
            row.apply_tool(tool)
            self._tools[tool.id] = row

    def sync_agents(self, agents: Iterable[AgentTreeNode]) -> None:
        materialized = tuple(agents)
        if not materialized:
            return
        self._history.update_agents(materialized)
        agents_by_call = {
            (agent.parent_run_id, agent.parent_batch_id, agent.parent_tool_call_id): agent
            for agent in materialized
            if agent.parent_tool_call_id is not None
        }
        for row in self._tools.values():
            if row.run_id is None:
                continue
            agent = agents_by_call.get((row.run_id, row.tool.batch_id, row.tool_call_id))
            if agent is not None:
                row.apply_agent(agent)

    async def add_command_output(self, output: str | TranscriptEntry) -> None:
        """Present a command result as a single line or a multiline message frame."""
        await self._dismiss_welcome()
        await self.finish_assistant()
        if isinstance(output, str):
            output = TranscriptEntry(
                kind="notice" if len(output.splitlines()) <= 1 else "command", text=output
            )
        self._history.append(output)

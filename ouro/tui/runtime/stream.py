"""Read ordered engine events and project the active conversation in memory."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable
from dataclasses import dataclass, replace
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any, Literal, Self

from ouro.server.client import EngineClient
from ouro.tui.runtime.decoders import (
    read_compactions,
    read_inputs,
    read_message,
    read_metrics,
    read_result,
    read_run,
    read_session,
    read_tree,
    timestamp,
)
from ouro.tui.runtime.models import (
    RUNTIME_TOOL_ARGUMENT_TAIL_MAX_CHARS,
    AgentTreeNode,
    AgentTreeSnapshot,
    EventRecord,
    LoadedSession,
    McpServerStatus,
    PendingInteraction,
    RunResult,
    RuntimeActivitySnapshot,
    RuntimeToolCallActivity,
    SessionContextStatus,
    SessionObservationBatch,
    SessionObservationSnapshot,
    SessionView,
)
from ouro.tui.runtime.status import RuntimeActivity, SupervisorRunStatus, run_display_status


def read_snapshot(
    head: dict[str, Any], previous: SessionObservationSnapshot | None = None
) -> SessionObservationSnapshot:
    payload = head["payload"]
    session = read_session(payload["session"])
    stream = payload["stream"]
    rid = head["run_id"]
    calls = []
    pending = []
    for item in payload.get("tools", ()):
        cid, status = item["id"], item["status"]
        calls.append(
            RuntimeToolCallActivity(
                run_id=rid,
                batch_id=item["batch_id"],
                turn_id=item.get("turn_id"),
                id=cid,
                name=item["name"],
                index=item["index"],
                arguments=item["arguments"],
                started_at=timestamp(item.get("started_at")),
                status=status,
            )
        )
        if (
            rid
            and payload["status"] == "suspended"
            and status in {"waiting_approval", "waiting_user"}
        ):
            pending.append(
                PendingInteraction(
                    "approval" if status == "waiting_approval" else "question",
                    rid,
                    cid,
                    item["name"],
                    session_id=session.session_id,
                    request=interaction_request(item),
                    arguments=item["arguments"],
                    batch_id=item["batch_id"],
                    attempt=item["attempt"],
                    wait_id=item.get("wait_id"),
                )
            )
    for item in stream["tool_calls"]:
        calls.append(
            RuntimeToolCallActivity(
                run_id=rid,
                batch_id=stream["request_id"],
                id=item["id"] or f"stream/{item['index']}",
                name=item["name"],
                index=item["index"],
                status="streaming",
                argument_stream_tail=item["arguments"][-RUNTIME_TOOL_ARGUMENT_TAIL_MAX_CHARS:]
                or None,
            )
        )
    status = payload.get("context_status")
    context = _context(status) if status else None
    if payload.get("reuse_history"):
        if previous is None or previous.session.history_epoch != session.history_epoch:
            raise ConnectionError("Missing conversation history for this snapshot")
        active = read_run(payload["active_run"])
        runs = tuple(active if r.run_id == active.run_id else r for r in previous.runs)
        messages = previous.messages
        compactions = previous.compactions
        recent = previous.recent_run_id
        count = previous.message_count
        before = previous.next_before_seq
        effective = previous.effective_metrics
        if "context_status" not in payload:
            context = previous.context_status
        elif context and context.active_compaction_id == session.active_compaction_id:
            effective = None
    else:
        history = payload["history"]
        messages = tuple(read_message(m) for m in history["messages"])
        runs = tuple(read_run(r) for r in payload["runs"])
        compactions = read_compactions(payload["compactions"], messages)
        recent = payload["summary"]["recent_run_id"]
        count = payload["summary"]["message_count"]
        before = history["next_before_seq"]
        metrics = next(
            (
                row["metrics_after"]
                for row in payload["compactions"]
                if row["compaction_id"] == session.active_compaction_id
                and (context is None or context.active_compaction_id != row["compaction_id"])
            ),
            None,
        )
        effective = read_metrics(metrics) if metrics else None
    return SessionObservationSnapshot(
        session=session,
        recent_run_id=recent,
        message_count=count,
        effective_metrics=effective,
        request_id=stream["request_id"],
        request_started_at=timestamp(stream["started_at"]),
        reasoning_ended_at=timestamp(stream["reasoning_ended_at"]),
        messages=messages,
        compactions=compactions,
        context_status=context,
        runs=runs,
        active_tool_calls=tuple(calls),
        pending_interactions=tuple(pending),
        text=stream["text"],
        reasoning=stream["reasoning"],
        queued_inputs=read_inputs(payload["inputs"]),
        next_before_seq=before,
    )


def _context(row: dict[str, Any]) -> SessionContextStatus:
    return SessionContextStatus(
        session_id=row["session_id"],
        run_id=row["run_id"],
        context_id=row["context_id"],
        response_message_id=row["response_message_id"],
        model_route=row["model_route"],
        provider_id=row["provider_id"],
        endpoint_id=row["endpoint_id"],
        model_id=row["model_id"],
        prepared_at=datetime.fromisoformat(row["prepared_at"]),
        completed_at=timestamp(row["completed_at"]),
        interrupted_at=timestamp(row["interrupted_at"]),
        metrics=read_metrics(row["metrics"]),
        active_compaction_id=row["active_compaction_id"],
        provider_reported_input_tokens=row["provider_reported_input_tokens"],
        provider_reported_cache_read_tokens=row["provider_reported_cache_read_tokens"],
    )


type EngineConnection = EngineClient | Awaitable[EngineClient]


class WindowStreams:
    """Keep the window connected until all SSE readers have exited."""

    def __init__(self, engine: EngineConnection | None):
        self._pending: Awaitable[EngineClient] | None = None
        if isinstance(engine, Awaitable):
            self._pending = engine
            engine = None
        self._engine = engine
        self.readers: set[asyncio.Task[None]] = set()
        self.servers: tuple[McpServerStatus, ...] = ()

    @property
    def engine(self) -> EngineClient:
        if self._engine is None:
            raise RuntimeError("Window is not connected")
        return self._engine

    async def connect(self, home: Path) -> None:
        if self._pending is not None:
            pending, self._pending = self._pending, None
            self._engine = await pending
        elif self._engine is None:
            self._engine = await EngineClient.connect(home)

    async def close(self) -> None:
        readers = tuple(self.readers)
        for reader in readers:
            if not reader.cancelling():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        if self._engine is not None:
            self._engine.close()
            self._engine = None

    async def follow_input(self, sid: str, iid: str) -> RunResult:
        return read_result(await self.engine.follow_input(sid, iid))

    async def follow_command(
        self, sid: str | None, inputs: tuple[str, ...]
    ) -> tuple[RunResult, ...]:
        runs = {}
        for iid in inputs:
            assert sid is not None
            result = await self.follow_input(sid, iid)
            runs[result.run.run_id] = result
        return tuple(runs.values())

    async def observe(self, sid: str) -> WindowObservation:
        return await WindowObservation.open(self.engine, sid, self.readers)

    async def subscribe_agent_tree(self, root_session_id: str) -> WindowTree:
        return await WindowTree.open(self.engine, root_session_id, self.readers)

    async def refresh_mcp(self) -> None:
        rows = await self.engine.request("GET", "/v1/mcp")
        self.servers = tuple(McpServerStatus(**row) for row in rows)

    async def mcp_changes(self) -> AsyncGenerator[None]:
        async with self.engine.events("/v1/mcp/stream") as events:
            async for event in events:
                self.servers = tuple(McpServerStatus(**row) for row in event["servers"])
                yield None


_STREAM_BATCH_LIMIT = 64


class WindowStream:
    def __init__(self, client: EngineClient, sid: str, view: str):
        self.client = client
        self.session_id = sid
        self.view = view
        self.queue: asyncio.Queue[list[dict[str, Any]] | Exception | None] = asyncio.Queue(1)
        self.reader = asyncio.create_task(self._read())
        self.closed = False

    async def _read(self) -> None:
        try:
            async with self.client.stream(
                self.session_id, view=self.view, reuse_history=self.view == "conversation"
            ) as events:
                pending: list[dict[str, Any]] = []
                async for event in events:
                    # The queue owns at most one batch. Never delay a fragment to fill it.
                    if (
                        not self.queue.empty()
                        and len(pending) < _STREAM_BATCH_LIMIT
                        and event["kind"] in {"text_delta", "reasoning_delta", "tool_call_delta"}
                        and event["kind"] == pending[0]["kind"]
                        and event["run_id"] == pending[0]["run_id"]
                        and event["payload"].get("index", 0)
                        == pending[0]["payload"].get("index", 0)
                    ):
                        pending.append(event)
                    else:
                        pending = [event]
                        await self.queue.put(pending)
        except Exception as exc:
            await self.queue.put(exc)
        else:
            await self.queue.put(None)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.reader.cancel()

    async def receive(self) -> dict[str, Any]:
        batch = await self.queue.get()
        if isinstance(batch, Exception):
            raise batch
        if batch is None or batch[0]["kind"] == "removed":
            raise StopAsyncIteration
        event = batch[0]
        if len(batch) == 1:
            return event
        if event["kind"] == "tool_call_delta":
            payload = {
                key: "".join(part["payload"].get(key) or "" for part in batch)
                for key in ("id_delta", "name_delta", "arguments_delta")
            }
            return {**event, "payload": {**event["payload"], **payload}}
        return {**event, "payload": {"text": "".join(part["payload"]["text"] for part in batch)}}


class WindowTree(WindowStream, AsyncIterator[AgentTreeSnapshot]):
    root_session_id: str
    initial_snapshot: AgentTreeSnapshot

    @classmethod
    async def open(cls, client: EngineClient, root: str, readers: set[asyncio.Task[None]]) -> Self:
        stream = cls(client, root, "agents")
        readers.add(stream.reader)
        stream.reader.add_done_callback(readers.discard)
        stream.root_session_id = root
        try:
            event = await stream.receive()
            stream.initial_snapshot = read_tree(event["payload"])
            return stream
        except BaseException:
            stream.close()
            raise

    async def __anext__(self) -> AgentTreeSnapshot:
        event = await self.receive()
        return read_tree(event["payload"])


class WindowObservation(WindowStream, AsyncIterator[SessionObservationBatch]):
    def __init__(self, client: EngineClient, sid: str) -> None:
        super().__init__(client, sid, "conversation")
        self.initial_snapshot: SessionObservationSnapshot
        self._previous: SessionObservationSnapshot
        self.sequence = 0

    @classmethod
    async def open(cls, client: EngineClient, sid: str, readers: set[asyncio.Task[None]]) -> Self:
        view = cls(client, sid)
        readers.add(view.reader)
        view.reader.add_done_callback(readers.discard)
        try:
            event = await view.receive()
            if event["kind"] != "snapshot":
                raise ConnectionError("Engine stream did not start with a session snapshot")
            view.initial_snapshot = view._previous = read_snapshot(event)
            return view
        except BaseException:
            view.close()
            raise

    async def __anext__(self) -> SessionObservationBatch:
        while not self.closed:
            event = await self.receive()
            kind = event["kind"]
            if kind == "snapshot":
                self._previous = read_snapshot(event, self._previous)
                return SessionObservationBatch(
                    session_id=self.session_id,
                    history_epoch=self._previous.session.history_epoch,
                    snapshot=self._previous,
                )
            if kind == "metadata":
                session = read_session(event["payload"]["session"])
                return SessionObservationBatch(
                    session_id=self.session_id,
                    history_epoch=session.history_epoch,
                    metadata=session,
                )
            if kind in {"text_delta", "reasoning_delta", "tool_call_delta"}:
                self.sequence += 1
                delta = EventRecord(
                    session_id=self.session_id,
                    run_id=event["run_id"],
                    turn_id=self._previous.request_id,
                    history_epoch=self._previous.session.history_epoch,
                    sequence=self.sequence,
                    kind=kind,
                    payload=event["payload"],
                )
                return SessionObservationBatch(
                    session_id=self.session_id, history_epoch=delta.history_epoch, events=(delta,)
                )
        raise StopAsyncIteration


@dataclass(frozen=True, slots=True)
class TuiSessionObservation:
    loaded: LoadedSession
    subscription: WindowObservation
    control_session: SessionView


class SessionProjection:
    def __init__(self, snapshot: SessionObservationSnapshot) -> None:
        self._snapshot = snapshot
        session = snapshot.session
        self.session_id = session.session_id
        self.history_epoch = session.history_epoch
        self.message_sequence = snapshot.message_count
        self._delivery_sequence = -1
        self.pending_interactions = snapshot.pending_interactions
        self._text = StringIO()
        self._reasoning = StringIO()
        self.reasoning_started_at: datetime | None = None
        self.reasoning_duration_seconds: float | None = None
        rid = session.active_run_id or snapshot.recent_run_id
        run = next(
            (r for r in snapshot.runs if r.run_id == rid and r.history_epoch == self.history_epoch),
            None,
        )
        status: SupervisorRunStatus = run_display_status(run) if run else "idle"
        activity: RuntimeActivity
        if run and run.abort_requested and run.run_id == session.active_run_id:
            status = activity = "cancelling"
        elif status == "running":
            if any(c.status == "streaming" for c in snapshot.active_tool_calls):
                activity = "streaming_tool_call"
            elif snapshot.active_tool_calls:
                activity = "executing_tools"
            elif snapshot.text:
                activity = "streaming_text"
            elif snapshot.reasoning:
                activity = "streaming_reasoning"
            else:
                activity = "waiting_model"
        elif status == "queued":
            activity = "queued"
        elif status in {
            "waiting_approval",
            "waiting_user",
            "waiting_child",
            "completed",
            "aborted",
            "failed",
            "paused",
            "recoverable",
        }:
            activity = status
        else:
            activity = "idle"
        self.activity = RuntimeActivitySnapshot(
            session_id=self.session_id,
            history_epoch=self.history_epoch,
            run_id=run.run_id if run else None,
            status=status,
            activity=activity,
            tool_calls=snapshot.active_tool_calls,
            context_status=snapshot.context_status,
            effective_context_metrics=snapshot.effective_metrics
            or (snapshot.context_status.metrics if snapshot.context_status else None),
        )
        self._text.write(snapshot.text)
        self._reasoning.write(snapshot.reasoning)
        if snapshot.reasoning:
            self.reasoning_started_at = snapshot.request_started_at
        if snapshot.reasoning_ended_at and self.reasoning_started_at:
            duration = snapshot.reasoning_ended_at - self.reasoning_started_at
            self.reasoning_duration_seconds = max(0, duration.total_seconds())

    @property
    def pending_interaction(self) -> PendingInteraction | None:
        return next(iter(self.pending_interactions), None)

    @property
    def assistant_text(self) -> str:
        return self._text.getvalue()

    @property
    def reasoning_text(self) -> str:
        return self._reasoning.getvalue()

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        return self._snapshot.session.allowed_tools

    def apply_metadata(self, session: SessionView) -> None:
        self._snapshot = replace(self._snapshot, session=session)

    def is_queue_update(self, current: SessionObservationSnapshot) -> bool:
        """Keep the live turn only if the snapshot includes exactly the deltas already seen."""
        return (
            self.activity.status == "running"
            and self._snapshot.request_id is not None
            and self._snapshot.request_id == current.request_id
            and current.messages is self._snapshot.messages
            and not self.activity.tool_calls
            and replace(
                self._snapshot,
                text=self.assistant_text,
                reasoning=self.reasoning_text,
                queued_inputs=current.queued_inputs,
            )
            == current
        )

    def apply(self, event: EventRecord) -> bool:
        if (
            event.sequence <= self._delivery_sequence
            or event.session_id != self.session_id
            or event.run_id != self.activity.run_id
            or event.turn_id != self._snapshot.request_id
            or event.history_epoch != self.history_epoch
        ):
            return False
        activity: Literal["streaming_reasoning", "streaming_text", "streaming_tool_call"]
        calls = self.activity.tool_calls
        if event.kind == "reasoning_delta":
            self._reasoning.write(event.payload["text"])
            self.reasoning_started_at = (
                self.reasoning_started_at or self._snapshot.request_started_at or event.created_at
            )
            activity = "streaming_reasoning"
        elif event.kind == "text_delta":
            self._text.write(event.payload["text"])
            activity = "streaming_text"
        elif event.kind == "tool_call_delta":
            index = event.payload.get("index", 0)
            prefix = f"stream/{index}"
            position = next(
                (
                    i
                    for i, call in enumerate(calls)
                    if call.index == index and call.status == "streaming"
                ),
                len(calls),
            )
            previous = calls[position] if position < len(calls) else None
            identity = previous.id if previous and previous.id != prefix else ""
            name = previous.name if previous else ""
            tail = (previous.argument_stream_tail or "") if previous else ""
            arguments_delta = event.payload.get("arguments_delta") or ""
            call = RuntimeToolCallActivity(
                run_id=event.run_id,
                batch_id=event.turn_id,
                status="streaming",
                index=index,
                id=(identity + event.payload.get("id_delta", "")) or prefix,
                name=name + event.payload.get("name_delta", ""),
                argument_stream_tail=_argument_tail(tail, arguments_delta) or None,
            )
            if previous:
                calls = (*calls[:position], call, *calls[position + 1 :])
            elif not calls or index >= calls[-1].index:
                calls = (*calls, call)
            else:
                calls = tuple(sorted((*calls, call), key=lambda c: c.index))
            activity = "streaming_tool_call"
        else:
            return False
        if activity != "streaming_reasoning" and self.reasoning_started_at is not None:
            if self.reasoning_duration_seconds is None:
                duration = event.created_at - self.reasoning_started_at
                self.reasoning_duration_seconds = max(0, duration.total_seconds())
        self._delivery_sequence = event.sequence
        if activity != self.activity.activity or calls is not self.activity.tool_calls:
            self.activity = replace(self.activity, activity=activity, tool_calls=calls)
        return True


def _argument_tail(tail: str, delta: str) -> str:
    limit = RUNTIME_TOOL_ARGUMENT_TAIL_MAX_CHARS
    if len(delta) >= limit:
        return delta[-limit:]
    return (tail + delta)[-limit:]


def question_text(interaction: PendingInteraction) -> str:
    request = interaction.request
    if isinstance(request, dict):
        for key in ("question", "prompt", "message", "title"):
            value = request.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(request, str) and request.strip():
        return request.strip()
    return f"{interaction.tool_name} is waiting for your input"


def project_agent_interaction(row: dict[str, Any]) -> PendingInteraction:
    """Preserve the call identity required to resolve a child interaction."""
    call = row["call"]
    return PendingInteraction(
        kind="approval" if call["status"] == "waiting_approval" else "question",
        run_id=row["run_id"],
        tool_call_id=call["tool_call_id"],
        tool_name=call["tool_name"],
        request=interaction_request(call),
        arguments=call["arguments"],
        batch_id=call["batch_id"],
        attempt=call["attempt"],
        wait_id=call.get("wait_id"),
        session_id=row["session_id"],
        delegation_id=row["delegation_id"],
    )


def interaction_request(call: dict[str, Any]) -> object:
    request = (call.get("interaction") or {}).get("request")
    return request.get("data", request) if isinstance(request, dict) else request


FAILED_SUBAGENT_STATUSES = frozenset({"failed", "aborted", "recoverable"})


def subagent_task_status(agent: AgentTreeNode) -> str:
    if agent.status == "completed":
        return "done"
    if agent.status in FAILED_SUBAGENT_STATUSES:
        return "failed"
    if agent.status == "paused":
        return "paused"
    return subagent_execution_status(agent.execution_mode)


def subagent_execution_status(execution_mode: object) -> str:
    return "background" if execution_mode == "async" else "working"

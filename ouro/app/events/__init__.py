"""Session-scoped publication on the engine event loop."""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from io import StringIO

from ouro.kernel.tool import ToolBatchView
from ouro.kernel.values import DomainEvent, Json, JsonObject


def tool_activity(batch: ToolBatchView | None, checkpoint: JsonObject | None) -> list[Json]:
    if batch is None:
        return []
    submission = (checkpoint or {}).get("submission")
    turn_id = submission.get("turn_id") if isinstance(submission, dict) else None
    return [
        {
            "id": call.tool_call_id,
            "batch_id": call.batch_id,
            "turn_id": turn_id or call.batch_id,
            "index": call.seq,
            "attempt": call.attempt,
            "name": call.tool_name,
            "status": call.status,
            "started_at": call.started_at.isoformat() if call.started_at else None,
            "arguments": call.arguments,
            "interaction": call.public_interaction,
            "wait_id": call.wait_id,
            **{k: call.host[k] for k in ("parent_call_id", "step") if k in call.host},
        }
        for call in batch.calls
    ]


class ActiveStreamBuffer:
    def __init__(self) -> None:
        self.text = StringIO()
        self.reasoning = StringIO()
        self._tool_parts: dict[int, tuple[StringIO, StringIO, StringIO]] = defaultdict(
            lambda: (StringIO(), StringIO(), StringIO())
        )
        self.request_id: str | None = None

        self.started_at: datetime | None = None
        self.reasoning_ended_at: datetime | None = None

    def reset(self, request_id: str | None = None, started_at: datetime | None = None) -> None:
        self.request_id = request_id
        self.started_at = started_at
        self.reasoning_ended_at = None
        self._tool_parts.clear()
        for part in (self.text, self.reasoning):
            part.seek(0)
            part.truncate()

    def append(self, kind: str, text: str) -> None:
        if kind == "text_delta":
            self.text.write(text)
        elif kind == "reasoning_delta":
            self.reasoning.write(text)
        else:
            raise ValueError("unsupported stream delta")

    @property
    def has_tool_calls(self) -> bool:
        return bool(self._tool_parts)

    def append_tool(self, index: int, detail: JsonObject) -> None:
        identity, name, arguments = self._tool_parts[index]
        for key, part in (
            ("id_delta", identity),
            ("name_delta", name),
            ("arguments_delta", arguments),
        ):
            value = detail.get(key)
            if isinstance(value, str):
                part.write(value)

    def tool_calls(self) -> Iterator[tuple[int, str, str, str]]:
        for index, (identity, name, arguments) in sorted(self._tool_parts.items()):
            yield index, identity.getvalue(), name.getvalue(), arguments.getvalue()

    def snapshot(self) -> JsonObject:
        return {
            "request_id": self.request_id,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "reasoning_ended_at": self.reasoning_ended_at.isoformat()
            if self.reasoning_ended_at
            else None,
            "text": self.text.getvalue(),
            "reasoning": self.reasoning.getvalue(),
            "tool_calls": [
                {"index": i, "id": identity, "name": name, "arguments": args}
                for i, identity, name, args in self.tool_calls()
            ],
        }


class SessionActivity:
    def __init__(
        self, session_id: str, observations: set[asyncio.Queue[DomainEvent]] | None = None
    ) -> None:
        self.observations = observations
        self.session_id = session_id
        self.lock = asyncio.Lock()
        self.cancel: Callable[[], bool] | None = None
        self.stream = ActiveStreamBuffer()
        self.run_id: str | None = None
        self.state: JsonObject = {}
        self.listeners: set[Subscription] = set()
        self.users = 0

    def snapshot(self) -> DomainEvent:
        active = self.state.get("active_run_id")
        return DomainEvent(
            "snapshot",
            self.session_id,
            active if isinstance(active, str) else None,
            deepcopy(self.state) | {"stream": self.stream.snapshot()},
        )

    def publish(self, kind: str, payload: JsonObject) -> None:
        if self.observations and kind not in _DELTAS:
            event = DomainEvent(kind, self.session_id, self.run_id, deepcopy(payload))
            for queue in self.observations:
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(event)
        for listener in self.listeners:
            listener.publish(kind, payload)

    def set_state(self, fields: JsonObject) -> None:
        self.state.update(fields)
        self.publish("state", fields)

    def delta(self, kind: str, text: str) -> None:
        self.stream.append(kind, text)
        if self.listeners:
            self.publish(kind, {"text": text})


_DELTAS = {"text_delta", "reasoning_delta", "tool_call_delta"}


class Subscription:
    def __init__(self, activity: SessionActivity, capacity: int, include_deltas: bool) -> None:
        self.include_deltas = include_deltas
        self.activity = activity
        self.queue: asyncio.Queue[DomainEvent | None] = asyncio.Queue(capacity)
        self.queue.put_nowait(activity.snapshot())
        self.resync = False

    def publish(self, kind: str, payload: JsonObject) -> None:
        if self.resync or (not self.include_deltas and kind in _DELTAS):
            return
        if self.queue.full():
            while not self.queue.empty():
                self.queue.get_nowait()
            self.resync = True
            self.queue.put_nowait(None)
        else:
            data = (
                payload.copy() if kind in {"text_delta", "reasoning_delta"} else deepcopy(payload)
            )
            self.queue.put_nowait(
                DomainEvent(kind, self.activity.session_id, self.activity.run_id, data)
            )

    def _resolve(self, event: DomainEvent | None) -> DomainEvent:
        if event is None:
            self.resync = False
            return self.activity.snapshot()
        return event

    def current_snapshot(self) -> DomainEvent:
        while not self.queue.empty():
            event = self.queue.get_nowait()
            if event is not None and event.kind == "removed":
                return event
        self.resync = False
        return self.activity.snapshot()

    def get_nowait(self) -> DomainEvent:
        return self._resolve(self.queue.get_nowait())

    async def get(self) -> DomainEvent:
        return self._resolve(await self.queue.get())

    def empty(self) -> bool:
        return self.queue.empty()


class EventBus:
    def __init__(self) -> None:
        self._channels: dict[str, SessionActivity] = {}
        self._observers: set[asyncio.Queue[DomainEvent]] = set()

    @property
    def running(self) -> bool:
        return any(c.lock.locked() for c in self._channels.values())

    @contextmanager
    def observations(self) -> Iterator[asyncio.Queue[DomainEvent]]:
        queue: asyncio.Queue[DomainEvent] = asyncio.Queue(64)
        self._observers.add(queue)
        try:
            yield queue
        finally:
            self._observers.remove(queue)

    @contextmanager
    def session(self, session_id: str) -> Iterator[SessionActivity]:
        channel = self._channels.get(session_id)
        if channel is None:
            channel = self._channels[session_id] = SessionActivity(session_id, self._observers)
        channel.users += 1
        try:
            yield channel
        finally:
            channel.users -= 1
            if not channel.users:
                del self._channels[session_id]

    def abort(self, session_id: str, run_id: str) -> bool:
        channel = self._channels.get(session_id)
        return bool(channel and channel.run_id == run_id and channel.cancel and channel.cancel())

    @contextmanager
    def subscribe(
        self, session_id: str, head: JsonObject, *, capacity: int = 64, include_deltas: bool = True
    ) -> Iterator[Subscription]:
        if capacity < 1:
            raise ValueError("subscriber capacity must be positive")
        with self.session(session_id) as channel:
            if not channel.state:
                channel.state.update(head)
                active = head.get("active_run_id")
                channel.run_id = active if isinstance(active, str) else None
            queue = Subscription(channel, capacity, include_deltas)
            channel.listeners.add(queue)
            try:
                yield queue
            finally:
                channel.listeners.remove(queue)

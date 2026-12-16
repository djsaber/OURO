import asyncio
from contextlib import AsyncExitStack, closing
from types import TracebackType
from typing import Self

from ouro.app.context.history import RunHistory
from ouro.app.events import EventBus, SessionActivity
from ouro.kernel.driver import RunDriver
from ouro.kernel.ports.extensions import CapabilitySnapshot, ExtensionHostPort
from ouro.kernel.run import RunRecord
from ouro.kernel.values import JsonObject


class RunAttempt:
    """Own one session's execution lock and capability lease for one uninterrupted attempt."""

    def __init__(self, session_id: str, events: EventBus, host: ExtensionHostPort) -> None:
        self.session_id = session_id
        self.history = RunHistory()
        self.events = events
        self.host = host
        self._stack = AsyncExitStack()
        self.snapshot: CapabilitySnapshot
        self.activity: SessionActivity
        self.run: RunRecord
        self.rounds = 0
        self.aborted = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def __aenter__(self) -> Self:
        try:
            self.activity = self._stack.enter_context(self.events.session(self.session_id))
            await self._stack.enter_async_context(self.activity.lock)
            self.snapshot = self.host.snapshot()
            self._stack.callback(self._close_snapshot)
            self._stack.callback(self.activity.stream.reset)
            return self
        except BaseException:
            await self._stack.aclose()
            raise

    def _close_snapshot(self) -> None:
        self.snapshot.close()

    def begin_decision(self) -> None:
        previous = self.snapshot
        self.snapshot = self.host.snapshot()
        previous.close()

    def driver(self, driver_id: str) -> RunDriver:
        snapshot = self._stack.enter_context(closing(self.host.snapshot()))
        return snapshot.get_driver(driver_id)

    def cancel(self) -> bool:
        self.aborted.set()
        return bool(self.task and self.task.cancel())

    def check_cancelled(self) -> None:
        if self.aborted.is_set():
            raise asyncio.CancelledError

    def next_checkpoint(self) -> JsonObject:
        """Carry execution facts forward once the driver has consumed the batch."""
        checkpoint = (self.run.checkpoint or {}).copy()
        for key in (
            "results",
            "submission",
            "program",
            "tool_protocol",
            "next_index",
            "settling_batch_id",
            "skipped",
            "producer",
            "driver",
            "error_code",
        ):
            checkpoint.pop(key, None)
        return checkpoint

    def attach(self, run: RunRecord) -> None:
        self.run = run
        self.task = asyncio.current_task()
        self.activity.cancel = self.cancel
        self._stack.callback(setattr, self.activity, "cancel", None)
        self.activity.run_id = run.run_id
        self.activity.set_state(
            {"status": run.status, "active_run_id": run.run_id, "reason": run.suspend_reason}
        )

    async def __aexit__(
        self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self._stack.aclose()

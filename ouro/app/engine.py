"""In-process entry point for session, execution and configuration use cases."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, closing, suppress
from dataclasses import asdict
from time import monotonic
from typing import Any, Self

from ouro.app.agents import PendingInteraction
from ouro.app.agents.recovery import Recovery
from ouro.app.execution.engine import RunAborted, RunEngine
from ouro.app.plugins import Plugins
from ouro.app.sessions import Sessions
from ouro.app.settings import Settings
from ouro.app.tasks import Tasks
from ouro.kernel.context import BUILTIN_SUMMARY_STRATEGY
from ouro.kernel.errors import ConflictError, MissingRecordError, TreeMembershipChanged
from ouro.kernel.message import MessagePage
from ouro.kernel.run import RunRecord
from ouro.kernel.session import (
    SessionCatalogIssue,
    SessionListQuery,
    SessionState,
    SessionTreeQuery,
    TrashedTree,
)
from ouro.kernel.usage import UsageQuery, UsageReport
from ouro.kernel.values import DomainEvent, JsonObject


class OuroEngine:
    def __init__(
        self,
        sessions: Sessions,
        runs: RunEngine,
        plugins: Plugins,
        recovery: Recovery,
        tasks: Tasks,
        settings: Settings,
        close_resources: Callable[[], Awaitable[None]],
        start_resources: Callable[[], Awaitable[None]],
    ) -> None:
        self.sessions = sessions
        self.runs = runs
        self.snapshot = runs.capabilities
        self.plugins = plugins
        self.recovery = recovery
        self.agents = recovery.agents
        self.usage = recovery.agents.usage
        self.tasks = tasks
        self.settings = settings
        self.events = runs.events
        self.runs.on_start = self._started
        self.close_resources = close_resources
        self.start_resources = start_resources
        self.workers: list[asyncio.Task[None]] = []
        self.last_work = monotonic()
        self.closing = False
        self.observer: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        try:
            await self.start_resources()
            await self.plugins.start()
            self.observer = asyncio.create_task(self.sessions.observe_hooks())
            await asyncio.sleep(0)
            await self.tasks.recover()
            await self.recovery.recover()
            self.tasks.start()
            self.runs.recover_queue()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def busy(self) -> bool:
        return self.runs.scheduler.pending or self.events.running

    def daily_usage(self) -> UsageReport:
        return self.usage.query_period_usage(UsageQuery(group_by="date"))

    def start_workers(self, concurrency: int = 4) -> None:
        if self.workers or concurrency < 1 or self.closing:
            raise ValueError("invalid scheduler startup")
        self.workers = [asyncio.create_task(self._work()) for _ in range(concurrency)]

    async def _work(self) -> None:
        while not self.closing:
            try:
                await asyncio.create_task(self.serve_one())
            except asyncio.CancelledError:
                if self.closing:
                    raise
            except Exception:
                logging.getLogger(__name__).exception("Session execution failed")
            finally:
                self.last_work = monotonic()

    async def close(self) -> None:
        self.closing = True
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()
        try:
            try:
                if self.observer:
                    self.observer.cancel()
                    with suppress(asyncio.CancelledError):
                        await self.observer
                await self.tasks.close()
            finally:
                await self.plugins.host.close()
        finally:
            await self.close_resources()

    def _started(self, run: RunRecord) -> None:
        self.tasks.settle(run)
        session = self.sessions.get(run.session_id)
        if session.side_owner:
            self.agents.changed(session.side_owner)
        if run.origin == "delegation":
            root = session.meta.root_session_id
            if root != run.session_id:
                self.agents.changed(root)

    async def _execute[T: RunRecord | None](self, operation: Awaitable[T]) -> T:
        try:
            run = await operation
        except RunAborted as exc:
            # The parent may have finished before the child released its execution lock.
            if not self.closing and self.sessions.get(exc.run.session_id).meta.delegation_id:
                await self._settle(exc.run)
            raise
        if run is not None:
            await self._settle(run)
        return run

    async def _settle(self, run: RunRecord) -> None:
        self.tasks.settle(run)
        session = self.sessions.get(run.session_id)
        if session.side_owner:
            self.agents.changed(session.side_owner)
        root = session.meta.root_session_id
        for parent in await self.recovery.reconcile(root):
            self.tasks.settle(parent)
        if root != run.session_id:
            self.agents.changed(root)

    async def serve_one(self) -> RunRecord | None:
        return await self._execute(self.runs.serve_one())

    async def interrupt_agent(self, parent: str, handle: str, reason: str | None = None) -> None:
        stopped = self.agents.interrupt(parent, handle, reason)
        if stopped is not None:
            await self._settle(stopped)

    async def resolve_interaction(
        self, root: str, pending: PendingInteraction, answer: JsonObject
    ) -> RunRecord:
        link = self.agents.owned(root, pending.delegation_id)
        if (
            link.closed
            or pending.session_id != link.child_session_id
            or pending.call.status not in {"waiting_user", "waiting_approval"}
        ):
            raise ConflictError("interaction is outside the active delegation")
        return await self._execute(
            self.runs.resume(
                pending.session_id,
                pending.run_id,
                answers={pending.call.tool_call_id: answer},
                expected_call=pending.call,
            )
        )

    async def answer_call(
        self,
        session_id: str,
        run_id: str,
        batch_id: str,
        call_id: str,
        attempt: int,
        answer: JsonObject,
        *,
        wait_id: str | None = None,
    ) -> RunRecord:
        batch = self.sessions.query.get_active_tool_batch(session_id, run_id)
        call = (
            next(
                (
                    c
                    for c in batch.calls
                    if (c.batch_id, c.tool_call_id, c.attempt) == (batch_id, call_id, attempt)
                ),
                None,
            )
            if batch
            else None
        )
        if (
            call is None
            or call.wait_id != wait_id
            or call.status not in {"waiting_user", "waiting_approval"}
        ):
            raise ConflictError("interaction is no longer pending")
        return await self._execute(
            self.runs.resume(session_id, run_id, answers={call_id: answer}, expected_call=call)
        )

    def capabilities(self) -> dict[str, Any]:
        with closing(self.snapshot()) as capabilities:
            _, policy = self.agents.config.profiles()
            return {
                "tools": [
                    asdict(tool) | {"approval_exempt": tool.approval_exempt}
                    for tool in capabilities.tools.values()
                ],
                "compaction_strategies": [
                    BUILTIN_SUMMARY_STRATEGY,
                    *capabilities.compaction_strategies,
                ],
                "approval_reviewers": list(capabilities.approval_reviewers),
                "spawn_policy": policy,
                "tool_policies": [
                    asdict(item) for item in self.settings.tool_policies(capabilities.tools)
                ],
            }

    def run_result(self, sid: str, rid: str) -> dict[str, Any]:
        sessions = self.sessions
        run = sessions.query.get_run(sid, rid)
        result = sessions.query.run_result(sid, rid)
        final = None
        if result.message_id:
            page = sessions.query.list_messages(sid, message_id=result.message_id, limit=1)
            if page.messages:
                final = page.messages[0]
        return {
            "run": run,
            "final_text": final.text if final else "",
            "final_reasoning": final.reasoning_text if final else None,
            "final_request_id": final.turn_id if final else None,
            "resource_ids": result.resource_ids,
            "had_tool_error": result.had_tool_error,
            "usage": self.usage.query_run_usage(rid),
        }

    def inspect_context(self, session_id: str, *, content: bool = True) -> dict[str, Any]:
        return self.runs.pipeline.context.inspect(session_id, content=content)

    def conversation_history(
        self, sid: str, page: MessagePage, *extra_runs: str | None
    ) -> dict[str, Any]:
        ids = {m.run_id for m in page.messages if m.run_id}
        ids.update(rid for rid in extra_runs if rid)
        return {
            "history": page,
            "runs": self.sessions.query.list_runs(sid, ids),
            "compactions": self.sessions.query.list_compactions(sid),
        }

    def _view(
        self, event: DomainEvent, view: str | None, previous: SessionState | None = None
    ) -> dict[str, Any]:
        sid = event.session_id
        conversation = view == "conversation"
        payload: dict[str, Any] = dict(event.payload)
        if view == "agents" and event.kind == "snapshot":
            payload = dict(self.agents.tree_snapshot(sid))
            payload["main_status"] = self.sessions.get(sid).state.status
            payload["side_sessions"] = self.sessions.list(SessionListQuery(side_of=sid))
        elif event.kind == "metadata":
            payload["session"] = self.sessions.get(sid)
        elif event.kind == "snapshot":
            sessions = self.sessions
            session = sessions.get(sid)
            payload["session"] = session
            if conversation:
                payload["inputs"] = sessions.query.list_queued_inputs(sid)
                state = session.state
                if (
                    previous
                    and state.active_run_id
                    and state.active_run_id == previous.active_run_id
                    and state.history_epoch == previous.history_epoch
                    and state.last_message_id == previous.last_message_id
                    and state.active_compaction_id == previous.active_compaction_id
                ):
                    payload["reuse_history"] = True
                    payload["active_run"] = sessions.query.get_run(sid, state.active_run_id)
                else:
                    [summary] = sessions.list(SessionListQuery(session_id=sid, archived=None))
                    if isinstance(summary, SessionCatalogIssue):
                        raise ValueError(summary.catalog_error)
                    payload["summary"] = summary
                    payload.update(
                        self.conversation_history(
                            sid,
                            sessions.query.list_messages(sid, limit=200),
                            summary.recent_run_id,
                            summary.active_run_id,
                        )
                    )
                # A request can start or settle without changing the message head.
                payload.update(self.inspect_context(sid, content=False))
            else:
                payload["history"] = sessions.query.list_messages(sid)
        return {"kind": event.kind, "session_id": sid, "run_id": event.run_id, "payload": payload}

    async def observe(
        self, session_id: str, view: str | None = None, *, reuse_history: bool = False
    ) -> AsyncGenerator[dict[str, Any]]:
        with self.sessions.observe(session_id, include_deltas=view != "agents") as sub:
            previous = None
            while True:
                event = await sub.get()
                if view == "agents" and event.kind not in {
                    "snapshot",
                    "agents",
                    "state",
                    "removed",
                }:
                    continue
                refresh = view == "conversation" and event.kind in {
                    "state",
                    "input",
                    "modes",
                    "settings",
                    "resources",
                }
                if refresh or (view == "agents" and event.kind in {"state", "agents"}):
                    event = sub.current_snapshot()
                try:
                    update = self._view(event, view, previous)
                    if reuse_history and view == "conversation" and event.kind == "snapshot":
                        previous = update["payload"]["session"].state
                    yield update
                except MissingRecordError:
                    return

    async def trash_tree(
        self, session_id: str, confirmed: tuple[str, ...], *, from_catalog: bool = False
    ) -> TrashedTree:
        rows = self.sessions.query.list_sessions(SessionTreeQuery(session_id, from_catalog))
        members = tuple(row.session_id for row in rows)
        if members != tuple(sorted(confirmed)):
            raise TreeMembershipChanged("Session tree changed. Review its current members.")
        async with asyncio.timeout(10), AsyncExitStack() as locks:
            active = [(row.session_id, row.active_run_id) for row in rows if row.active_run_id]
            for sid, rid in active:
                if rid:
                    self.events.abort(sid, rid)
            for sid, rid in active:
                if rid:
                    await self.abort(sid, rid, "Session moved to trash")
            for sid in members:
                channel = locks.enter_context(self.events.session(sid))
                await locks.enter_async_context(channel.lock)
            owner = next((row.side_owner for row in rows if row.session_id == session_id), None)
            result = self.sessions.ledger.trash_tree(
                session_id, confirmed, from_catalog=from_catalog
            )
            if owner and owner not in members:
                self.agents.changed(owner)
            for sid in members:
                self.runs.scheduler.discard(sid)
                with self.events.session(sid) as channel:
                    channel.publish("removed", {"trash_id": result.trash_id})
            return result

    async def continue_session(self, session_id: str) -> RunRecord:
        epoch = self.sessions.get(session_id).state.history_epoch
        with self.events.session(session_id) as activity:
            if activity.lock.locked():
                raise ConflictError("Session already has an active execution")
            run = await self._execute(self.runs.run_next(session_id, continuation_epoch=epoch))
        assert run is not None
        return run

    async def resume(
        self, session_id: str, run_id: str, answers: dict[str, JsonObject] | None = None
    ) -> RunRecord:
        return await self._execute(self.runs.resume(session_id, run_id, answers=answers))

    async def abort(self, session_id: str, run_id: str, reason: str | None = None) -> RunRecord:
        return await self._execute(self.runs.abort(session_id, run_id, reason))

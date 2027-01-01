import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast

from ouro.app.events import EventBus
from ouro.kernel.context import CompactionRecord
from ouro.kernel.driver import (
    DriverResponse,
    DriverResume,
    DriverSuspended,
    DriverToolResult,
    InnerAgentLoop,
)
from ouro.kernel.errors import ConflictError, ContextBlockedError
from ouro.kernel.ports.extensions import Capabilities
from ouro.kernel.run import (
    TOOL_EXECUTION_FAILED,
    RunBudget,
    RunCheckpoint,
    RunRecord,
    TerminationReason,
)
from ouro.kernel.session import (
    SessionCatalogIssue,
    SessionListQuery,
    SessionSnapshot,
    select_input_batch,
)
from ouro.kernel.tool import ToolCallRecord
from ouro.kernel.values import Json, JsonObject, new_id

from .attempt import RunAttempt
from .limits import BudgetExhausted
from .pipeline import ToolExecutionFailed, TurnPipeline


class RunAborted(asyncio.CancelledError):
    """An explicit abort finished committing the run before propagating cancellation."""

    def __init__(self, run: RunRecord) -> None:
        super().__init__()
        self.run = run


class SessionScheduler:
    """FIFO of sessions with eligible work. Durable input order belongs to each session."""

    def __init__(self) -> None:
        self._ready: asyncio.Queue[str] = asyncio.Queue()
        self._queued: set[str] = set()

    @property
    def pending(self) -> bool:
        return bool(self._queued)

    def wake(self, session_id: str) -> None:
        if session_id not in self._queued:
            self._queued.add(session_id)
            self._ready.put_nowait(session_id)

    def discard(self, session_id: str) -> None:
        self._queued.discard(session_id)

    async def next_session(self) -> str:
        while True:
            session_id = await self._ready.get()
            if session_id in self._queued:
                self._queued.remove(session_id)
                return session_id


class DriverContext:
    def __init__(self, attempt: RunAttempt, pipeline: TurnPipeline) -> None:
        self.attempt = attempt
        self.pipeline = pipeline
        self.response: DriverResponse | None = None

    async def request_model(
        self, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> DriverResponse:
        self._require_closed()
        self.response = None
        self.attempt.begin_decision()
        prepared = await self.pipeline.prepare_turn(self.attempt, prompt=prompt, tools=tools)
        self.response = await self.pipeline.invoke_model(self.attempt, prepared)
        return self.response

    async def execute_model_tools(self, response_id: str, *, checkpoint: Json) -> DriverToolResult:
        if self.response is None or self.response.response_id != response_id:
            raise ConflictError("response does not belong to this decision")
        calls = self.response.tool_calls
        self.response = None
        return await self.pipeline.execute_tool_batch(self.attempt, calls, checkpoint)

    def _require_closed(self) -> None:
        if self.attempt.run.checkpoint.has_active_tools:
            raise ConflictError("finish the current tool submission first")

    async def execute_tools(
        self, calls: tuple[ToolCallRecord, ...], *, checkpoint: Json
    ) -> DriverToolResult:
        self._require_closed()
        self.response = None
        return await self.pipeline.execute_tool_batch(
            self.attempt, calls, checkpoint, source="driver"
        )

    async def may_finish(self, response_id: str) -> bool:
        if self.response is None or self.response.response_id != response_id:
            raise ConflictError("response does not belong to this decision")
        return await self.pipeline.may_finish(self.attempt, response_id, self.response.text)


class RunEngine:
    def __init__(
        self,
        events: EventBus,
        capabilities: Capabilities,
        pipeline: TurnPipeline,
        scheduler: SessionScheduler,
        default_budget: Callable[[SessionSnapshot], RunBudget | None] = lambda session: None,
    ) -> None:
        self.events = events
        self.capabilities = capabilities
        self.pipeline = pipeline
        self.scheduler = scheduler
        self.default_budget = default_budget
        self.on_start: Callable[[RunRecord], None] | None = None

    @asynccontextmanager
    async def open_attempt(self, session_id: str) -> AsyncGenerator[RunAttempt]:
        try:
            async with RunAttempt(session_id, self.events, self.capabilities) as attempt:
                yield attempt
        finally:
            state = self.pipeline.query.get_session(session_id).state
            if not state.active_run_id and not state.queue_paused:
                if self.pipeline.query.list_queued_inputs(session_id):
                    self.scheduler.wake(session_id)

    def schedule_continuation(self, session_id: str) -> None:
        session = self.pipeline.query.get_session(session_id)
        if session.state.active_run_id is None:
            self.pipeline.ledger.start_run(
                session_id,
                RunRecord(
                    session_id,
                    session.state.history_epoch,
                    origin="plugin",
                    budget=self.default_budget(session),
                    checkpoint=RunCheckpoint(phase="ready"),
                ),
                consumed_input_ids=(),
                messages=(),
                resume_if_pending=True,
            )
            self.scheduler.wake(session_id)

    def recover_queue(self) -> None:
        """Schedule eligible persisted inputs when opening an engine."""
        offset = 0
        while rows := self.pipeline.query.list_sessions(
            SessionListQuery(archived=None, ready_only=True, offset=offset)
        ):
            for row in rows:
                if not isinstance(row, SessionCatalogIssue):
                    self.scheduler.wake(row.session_id)
            offset += len(rows)

    async def compact(self, session_id: str) -> tuple[RunRecord, CompactionRecord | None]:
        async with self.open_attempt(session_id) as attempt:
            query = self.pipeline.query
            session = query.get_session(session_id)
            if session.state.active_run_id:
                raise ConflictError("Manual compaction requires an idle session")
            run = self.pipeline.ledger.start_run(
                session_id,
                RunRecord(session_id, session.state.history_epoch, kind="compaction"),
                consumed_input_ids=(),
                messages=(),
            )
            attempt.attach(run)
            attempt.activity.publish("compaction", {"phase": "started"})
            record = None
            try:
                prepared = await self.pipeline.context.prepare(
                    query.get_session(session_id), attempt.snapshot, compact=True
                )
                identity = prepared.request.header.context.get("previous_id")
                if identity and identity != session.state.active_compaction_id:
                    record = next(
                        c for c in query.list_compactions(session_id) if c.compaction_id == identity
                    )
                ended = run.transition("completed")
                phase = "completed" if record else "skipped"
            except asyncio.CancelledError:
                ended = run.transition("terminated", termination_reason="aborted")
                phase = "aborted"
            except Exception as exc:
                ended = replace(
                    run.transition("terminated", termination_reason="failed"), error=str(exc)
                )
                phase = "failed"
            self.pipeline.ledger.finish_run(session_id, ended)
            attempt.activity.publish(
                "compaction",
                {"phase": phase, "compaction_id": record.compaction_id if record else None},
            )
            attempt.activity.set_state(
                {
                    "active_run_id": None,
                    "status": "failed" if phase == "failed" else "idle",
                    "tools": [],
                    "reason": None,
                }
            )
            return ended, record

    async def serve_one(self) -> RunRecord | None:
        session_id = await self.scheduler.next_session()
        return await self.run_next(session_id)

    async def run_next(
        self,
        session_id: str,
        *,
        driver_id: str = "default",
        budget: RunBudget | None = None,
        continuation_epoch: int | None = None,
    ) -> RunRecord | None:
        async with self.open_attempt(session_id) as attempt:
            session = self.pipeline.query.get_session(session_id)
            if continuation_epoch is not None and session.state.history_epoch != continuation_epoch:
                raise ConflictError("Session history changed before continuation")
            if session.state.active_run_id:
                active = self.pipeline.query.get_run(session_id, session.state.active_run_id)
                if active.status == "queued":
                    active = active.transition("running")
                    self.pipeline.ledger.commit_turn_step(session_id, active, messages=())
                    attempt.attach(active)
                    return await self._drive(attempt, None)
                if active.status == "running":
                    attempt.attach(active)
                    return await self._drive(attempt, None, recover=True)
                return active if continuation_epoch is not None else None
            if session.state.queue_paused and continuation_epoch is None:
                return None
            inputs = self.pipeline.query.list_queued_inputs(session_id)
            if not inputs:
                if continuation_epoch is None:
                    return None
                run = self._continuation(session)
                run = self.pipeline.ledger.start_run(
                    session_id, run, consumed_input_ids=(), messages=()
                )
                attempt.attach(run)
                return await self._drive(attempt, None, recover=True)
            selected = select_input_batch(
                inputs,
                all_at_once=self.pipeline.consume_all(),
                default_driver=driver_id,
            )
            item = selected[0]
            producer = next((entry for entry in selected if entry.source != "user"), None)
            host = producer.payload if producer and producer.source == "host" else {}
            run = RunRecord(
                session_id,
                session.state.history_epoch,
                run_id=item.input_id if item.source in {"delegation", "task"} else new_id("run"),
                driver_id=str(item.payload.get("driver_id", driver_id)),
                budget=budget or self.default_budget(session),
                checkpoint=RunCheckpoint(
                    initiator_id=cast(str | None, host.get("host_source_id")),
                    parent_run_id=cast(str | None, host.get("parent_run_id")),
                    automatic=item.payload.get("automatic") is True,
                    model_route=cast(str | None, item.payload.get("model_route")),
                ),
                origin=producer.source if producer else "follow_up",
            )
            messages, captures = await self.pipeline.files.messages(session_id, selected)
            run = self.pipeline.ledger.start_run(
                session_id,
                run,
                consumed_input_ids=tuple(entry.input_id for entry in selected),
                messages=messages,
                captures=captures,
            )
            attempt.attach(run)
            return await self._drive(attempt, None)

    def _continuation(self, session: SessionSnapshot) -> RunRecord:
        query = self.pipeline.query
        sid = session.meta.session_id
        recent = query.get_run(sid)
        if recent and recent.history_epoch == session.state.history_epoch:
            if recent.status == "terminated":
                return recent
            raise ConflictError(f"Cannot continue a {recent.status} run")
        before = None
        while session.state.history_epoch or session.lineage:
            page = query.list_messages(sid, before_seq=before)
            if any(m.input_id or m.role == "user" for m in page.messages):
                return RunRecord(
                    sid, session.state.history_epoch, budget=self.default_budget(session)
                )
            before = page.next_before_seq
            if before is None:
                break
        raise ConflictError("No retained input to continue")

    async def abort(self, session_id: str, run_id: str, reason: str | None = None) -> RunRecord:
        self.events.abort(session_id, run_id)
        run = self.pipeline.query.get_run(session_id, run_id)
        if run.status in {"completed", "terminated"}:
            return run
        run = replace(run, abort_requested=True, error=reason)
        try:
            self.pipeline.ledger.commit_turn_step(session_id, run, messages=())
        except ConflictError:
            pass
        async with self.open_attempt(session_id) as attempt:
            current = self.pipeline.query.get_run(session_id, run_id)
            if current.status in {"completed", "terminated"}:
                return current
            attempt.attach(current)
            await self.pipeline.settle_run(
                attempt,
                terminal=replace(
                    current.transition("terminated", termination_reason="aborted"),
                    abort_requested=True,
                ),
            )
            return attempt.run

    async def resume(
        self,
        session_id: str,
        run_id: str,
        *,
        answers: dict[str, JsonObject] | None = None,
        expected_call: ToolCallRecord | None = None,
    ) -> RunRecord:
        async with self.open_attempt(session_id) as attempt:
            session = self.pipeline.query.get_session(session_id)
            if session.state.active_run_id != run_id:
                raise ConflictError("run no longer owns this session")
            run = self.pipeline.query.get_run(session_id, run_id)
            batch = self.pipeline.query.get_active_tool_batch(session_id, run_id)
            if run.history_epoch != session.state.history_epoch:
                raise ConflictError("run no longer owns this history")
            waiting = (
                {c.tool_call_id: c for c in batch.latest if c.status.startswith("waiting_")}
                if batch
                else {}
            )
            if expected_call:
                current = waiting.get(expected_call.tool_call_id)
                if (
                    not current
                    or current.key != expected_call.key
                    or current.status != expected_call.status
                    or current.wait_id != expected_call.wait_id
                    or set(answers or {}) != {current.tool_call_id}
                ):
                    raise ConflictError("the requested interaction has changed")
            for identity, event in (answers or {}).items():
                pending = waiting.get(identity)
                if not pending or (not expected_call and pending.wait_id is not None):
                    raise ConflictError("answer does not match a pending call")
                if (
                    pending.status == "waiting_approval"
                    and type(event.get("approved")) is not bool
                    or pending.status == "waiting_user"
                    and ("approved" in event or event.get("kind") == "unattended")
                    or pending.status == "waiting_child"
                    and (
                        not expected_call
                        or event.get("delegation_id")
                        != (pending.interaction or {}).get("delegation_id")
                    )
                ):
                    raise ConflictError("answer does not match the wait type")
                if "for_session" in event and (
                    pending.status != "waiting_approval"
                    or type(event["for_session"]) is not bool
                    or event["for_session"]
                    and (
                        event["approved"] is not True
                        or "arguments" in event
                        or session.meta.kind != "primary"
                        or not pending.authority.binding
                    )
                ):
                    raise ConflictError("invalid session tool approval")
            if run.status == "suspended":
                if not answers:
                    return run
                run = run.transition("running")
                self.pipeline.ledger.commit_turn_step(session_id, run, messages=())
            attempt.attach(run)
            return await self._drive(attempt, answers, recover=True)

    async def _drive(
        self,
        attempt: RunAttempt,
        answers: dict[str, JsonObject] | None,
        *,
        recover: bool = False,
    ) -> RunRecord:
        if self.on_start:
            self.on_start(attempt.run)
        context = DriverContext(attempt, self.pipeline)
        try:
            resume = None
            checkpoint = attempt.run.checkpoint
            attempt.rounds = checkpoint.rounds
            if attempt.run.abort_requested:
                await self.pipeline.settle_run(
                    attempt,
                    terminal=attempt.run.transition("terminated", termination_reason="aborted"),
                )
                return attempt.run
            if recover:
                batch = self.pipeline.query.get_active_tool_batch(
                    attempt.session_id, attempt.run.run_id
                )
                phase = checkpoint.phase
                if phase in {"model_tools", "assistant"} and attempt.run.driver_id != "default":
                    raise BudgetExhausted("driver decision interrupted before checkpoint")
                if batch or checkpoint.has_active_tools:
                    driver_state = "turn" if phase == "model_tools" else checkpoint.driver
                    result = await self.pipeline.execute_tool_batch(
                        attempt, (), driver_state, answers=answers, source="recovery"
                    )
                    if result.suspended:
                        return attempt.run
                    resume = DriverResume(driver_state, result.results)
                elif phase == "request":
                    raise ConflictError(
                        "model request interrupted before its response was committed"
                    )
                elif phase == "assistant":
                    msg = self.pipeline.response_message(attempt)
                    if await self.pipeline.may_finish(attempt, msg.turn_id or "", msg.text):
                        await self.pipeline.settle_run(attempt)
                        return attempt.run
                elif phase == "after_tools" and attempt.run.driver_id != "default":
                    resume = DriverResume(
                        checkpoint.driver, self.pipeline.committed_results(attempt)
                    )
            driver = (
                InnerAgentLoop(context.may_finish)
                if attempt.run.driver_id == "default"
                else attempt.driver(attempt.run.driver_id)
            )
            result_from_driver = await driver(context, resume)
            if isinstance(result_from_driver, DriverSuspended):
                if attempt.run.status != "suspended":
                    raise ConflictError("driver suspended without a durable wait")
            else:
                if result_from_driver.response_id is not None:
                    response = context.response
                    if (
                        response is None
                        or response.tool_calls
                        or (response.response_id, response.text)
                        != (result_from_driver.response_id, result_from_driver.text)
                    ):
                        raise ConflictError("final response does not match the current model reply")
                await self.pipeline.settle_run(attempt, result_from_driver)
        except (Exception, asyncio.CancelledError) as exc:
            reason: TerminationReason = (
                "aborted"
                if isinstance(exc, asyncio.CancelledError)
                else "paused"
                if isinstance(exc, (BudgetExhausted, ContextBlockedError))
                else "failed"
            )
            error = str(exc)
            if reason == "aborted":
                error = (
                    self.pipeline.query.get_run(attempt.session_id, attempt.run.run_id).error
                    or error
                )
            if isinstance(exc, ToolExecutionFailed):
                # A failure can surface on either side of COMMIT. Settle only from
                # durable progress. A failed read must leave recovery to the next owner.
                saved = self.pipeline.query.get_run(attempt.session_id, attempt.run.run_id)
                if saved.status != "running":
                    raise
                attempt.run = saved.with_checkpoint(
                    saved.checkpoint.with_error_code(TOOL_EXECUTION_FAILED)
                )
            ended = replace(
                attempt.run.transition("terminated", termination_reason=reason),
                error=error,
                abort_requested=reason == "aborted" or attempt.run.abort_requested,
            )
            await self.pipeline.settle_run(attempt, terminal=ended)
            if isinstance(exc, asyncio.CancelledError):
                if attempt.aborted.is_set():
                    raise RunAborted(attempt.run) from exc
                raise
        return attempt.run

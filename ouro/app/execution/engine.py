import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace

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
from ouro.kernel.ports.extensions import ExtensionHostPort
from ouro.kernel.run import RunBudget, RunRecord, TerminationReason
from ouro.kernel.session import (
    SessionCatalogIssue,
    SessionListQuery,
    SessionSnapshot,
    select_input_batch,
)
from ouro.kernel.tool import ToolCallRecord, ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject, new_id

from .attempt import RunAttempt
from .pipeline import BudgetExhausted, TurnPipeline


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

    async def execute_tools(
        self, calls: tuple[ToolCallRecord, ...], *, checkpoint: Json
    ) -> DriverToolResult:
        self.response = None
        return await self.pipeline.execute_tool_batch(
            self.attempt, calls, checkpoint, programmatic=True
        )

    async def may_finish(self, response_id: str) -> bool:
        if self.response is None or self.response.response_id != response_id:
            raise ConflictError("response does not belong to this decision")
        return await self.pipeline.may_finish(self.attempt, response_id, self.response.text)


class RunEngine:
    def __init__(
        self,
        events: EventBus,
        host: ExtensionHostPort,
        pipeline: TurnPipeline,
        scheduler: SessionScheduler,
        default_budget: Callable[[SessionSnapshot], RunBudget | None] = lambda session: None,
    ) -> None:
        self.events = events
        self.host = host
        self.pipeline = pipeline
        self.scheduler = scheduler
        self.default_budget = default_budget

    @asynccontextmanager
    async def open_attempt(self, session_id: str) -> AsyncIterator[RunAttempt]:
        try:
            async with RunAttempt(session_id, self.events, self.host) as attempt:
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
                    checkpoint={"phase": "ready"},
                ),
                consumed_input_ids=(),
                messages=(),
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
                identity = prepared.header.context.get("previous_id")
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

    async def serve_one(
        self, *, on_start: Callable[[RunRecord], None] | None = None
    ) -> RunRecord | None:
        session_id = await self.scheduler.next_session()
        return await self.run_next(session_id, on_start=on_start)

    async def run_next(
        self,
        session_id: str,
        *,
        driver_id: str = "default",
        budget: RunBudget | None = None,
        continuation_epoch: int | None = None,
        on_start: Callable[[RunRecord], None] | None = None,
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
                    if on_start:
                        on_start(active)
                    return await self._drive(attempt, None)
                if active.status == "running":
                    attempt.attach(active)
                    return await self._drive(attempt, None, recover=True, interrupted=True)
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
                all_at_once=self.pipeline.consumption_mode == "all_at_once",
                default_driver=driver_id,
            )
            item = selected[0]
            producer = next((entry for entry in selected if entry.source != "user"), None)
            attribution: JsonObject = {}
            if producer and producer.source == "host":
                attribution = {
                    "initiator_id": producer.payload["host_source_id"],
                    "parent_run_id": producer.payload.get("parent_run_id"),
                }
            run = RunRecord(
                session_id,
                session.state.history_epoch,
                run_id=item.input_id if item.source in {"delegation", "task"} else new_id("run"),
                driver_id=str(item.payload.get("driver_id", driver_id)),
                budget=budget or self.default_budget(session),
                checkpoint={
                    **attribution,
                    "automatic": item.payload.get("automatic") is True,
                    "model_route": item.payload.get("model_route"),
                },
                origin=producer.source if producer else "follow_up",
            )
            run = self.pipeline.ledger.start_run(
                session_id,
                run,
                consumed_input_ids=tuple(entry.input_id for entry in selected),
                messages=await self.pipeline.files.messages(session_id, selected),
            )
            attempt.attach(run)
            if on_start:
                on_start(run)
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
            if expected_call and (
                not batch
                or not any(
                    (c.batch_id, c.tool_call_id, c.attempt, c.status)
                    == (
                        expected_call.batch_id,
                        expected_call.tool_call_id,
                        expected_call.attempt,
                        expected_call.status,
                    )
                    for c in batch.calls
                )
            ):
                raise ConflictError("the requested interaction has changed")
            if answers and (
                not batch
                or set(answers)
                - {c.tool_call_id for c in batch.calls if c.status.startswith("waiting_")}
            ):
                raise ConflictError("answer does not match a pending call")
            interrupted = run.status == "running"
            if run.status == "suspended":
                if not answers:
                    return run
                run = run.transition("running")
                self.pipeline.ledger.commit_turn_step(session_id, run, messages=())
            attempt.attach(run)
            return await self._drive(attempt, answers, recover=True, interrupted=interrupted)

    async def _drive(
        self,
        attempt: RunAttempt,
        answers: dict[str, JsonObject] | None,
        *,
        recover: bool = False,
        interrupted: bool = False,
    ) -> RunRecord:
        context = DriverContext(attempt, self.pipeline)
        try:
            resume = None
            checkpoint = attempt.run.checkpoint or {}
            rounds = checkpoint.get("rounds", 0)
            attempt.rounds = rounds if isinstance(rounds, int) else 0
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
                if batch:
                    if interrupted:
                        self.pipeline.tools.recover(attempt, batch)
                    result = await self.pipeline.execute_tool_batch(
                        attempt, batch.calls, checkpoint.get("driver"), answers=answers
                    )
                    if result.suspended:
                        return attempt.run
                    resume = DriverResume(checkpoint.get("driver"), result.results)
                elif checkpoint.get("phase") == "request":
                    raise ConflictError(
                        "model request interrupted before its response was committed"
                    )
                elif checkpoint.get("phase") in {"model_tools", "assistant"}:
                    msg = self.pipeline.query.list_messages(attempt.session_id, limit=1).messages[
                        -1
                    ]
                    if checkpoint.get("message_id") != msg.message_id:
                        raise ConflictError("response checkpoint does not match the current head")
                    if attempt.run.driver_id != "default":
                        raise BudgetExhausted("driver decision interrupted before checkpoint")
                    if checkpoint["phase"] == "assistant":
                        if await self.pipeline.may_finish(attempt, msg.turn_id or "", msg.text):
                            await self.pipeline.settle_run(attempt)
                            return attempt.run
                    else:
                        calls = tuple(
                            ToolCallRecord(
                                msg.turn_id or "",
                                str(b["tool_call_id"]),
                                n if isinstance(n := b.get("index"), int) else i,
                                str(b["name"]),
                                args,
                                interaction=v
                                if isinstance(v := b.get("admission"), dict)
                                else None,
                            )
                            for i, b in enumerate(
                                msg.content if isinstance(msg.content, list) else []
                            )
                            if b.get("type") == "tool_call"
                            and isinstance(args := b.get("arguments"), dict)
                        )
                        result = await self.pipeline.execute_tool_batch(attempt, calls, "turn")
                        if result.suspended:
                            return attempt.run
                        resume = DriverResume("turn", result.results)
                elif checkpoint.get("phase") == "after_tools":
                    rows = checkpoint.get("results")
                    outcomes = (
                        tuple(
                            ToolOutcomeRecord(
                                str(r["batch"]), str(r["id"]), int(n), v, bool(r.get("is_error"))
                            )
                            for r in rows
                            if isinstance(r, dict)
                            and isinstance(n := r.get("attempt"), int)
                            and isinstance(v := r.get("result"), dict)
                        )
                        if isinstance(rows, list)
                        else ()
                    )
                    resume = DriverResume(checkpoint.get("driver"), outcomes)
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
            ended = replace(
                attempt.run.transition("terminated", termination_reason=reason),
                error=error,
                abort_requested=reason == "aborted" or attempt.run.abort_requested,
            )
            await self.pipeline.settle_run(attempt, terminal=ended)
            if isinstance(exc, asyncio.CancelledError):
                raise
        return attempt.run

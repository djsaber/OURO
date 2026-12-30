"""Advance one admitted program. The interpreter never owns a tool or an approval."""

import asyncio
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime
from typing import cast

from ouro.app.context.programmatic import ProgramDirectory
from ouro.kernel import program as ptc
from ouro.kernel.driver import DriverToolResult
from ouro.kernel.errors import ConfigError
from ouro.kernel.exchange import read_observation
from ouro.kernel.message import MessageMeta
from ouro.kernel.ports.storage import SessionQueryPort, ToolHistoryPort
from ouro.kernel.ports.tools import ProgramCompleted, ProgramRuntime, ToolRequest
from ouro.kernel.program import ProgramError
from ouro.kernel.submission import Submission, interrupted_call, tool_receipt
from ouro.kernel.tool import ToolBatchView, ToolCallRecord, ToolOutcomeRecord
from ouro.kernel.values import JsonObject, now

from .attempt import RunAttempt
from .limits import BudgetExhausted, RunLimits
from .settlement import Publication, Settlement
from .tools import ToolBatchExecutor


@dataclass(frozen=True, slots=True)
class Programs:
    runtime: Callable[[], ProgramRuntime]
    directory: Callable[[], ProgramDirectory | None] = lambda: None


class ProgramExecution:
    def __init__(
        self,
        attempt: RunAttempt,
        plan: Submission,
        submitted_at: datetime,
        tools: ToolBatchExecutor,
        limits: RunLimits,
        programs: Callable[[], ProgramRuntime],
        query: SessionQueryPort,
        history: ToolHistoryPort,
    ) -> None:
        self.attempt = attempt
        self.plan = plan
        self.submitted_at = submitted_at
        self.tools = tools
        self.limits = limits
        self.programs = programs
        self.query = query
        self.history = history
        self.progress = ptc.ProgramProgress.restore(plan, attempt.run.checkpoint)
        self.observations: list[JsonObject] = []
        self.delivered: dict[str, ptc.DeliveredResource] = {}

    def start(self) -> JsonObject:
        """Checkpoint the first start without occupying the active batch needed by steps."""
        self.progress = replace(self.progress, parent=self.progress.parent.start())
        return self.progress.checkpoint()

    async def execute(
        self, active: ToolBatchView | None, answers: dict[str, JsonObject] | None
    ) -> DriverToolResult:
        if active:
            (current,) = active.latest
            self.progress.check_step(current, self.progress.settled_step + 1)
        try:
            self._check_stop()
            if active:
                # No replay is necessary to park a wait or close a known interruption.
                event = (answers or {}).get(current.tool_call_id)
                settling = self.attempt.run.checkpoint.settling_batch_id
                if settling or not ptc.needs_replay(current, event):
                    await self._step(current, active, answers)
                    return DriverToolResult(True)
            code = self.progress.source()
            async with aclosing(self.programs()) as runtime:
                result = await self._drive(runtime, code, active, answers)
            if result is None:
                return DriverToolResult(True)
        except ProgramError as exc:
            if active:
                remaining = self.query.get_active_tool_batch(
                    self.attempt.session_id, self.attempt.run.run_id
                )
                if remaining:
                    if remaining.latest[0].status == "completed":
                        exc = ProgramError(
                            exc.code, f"{exc} Active result recorded. Session changes not applied."
                        )
                    self._abandon_step(remaining, exc)
            return self._publish(self.progress.stopped_parent(exc))
        return self._publish(replace(self.progress.parent, status="completed"), result)

    def _check_stop(self) -> None:
        if self.progress.stop:
            raise self.progress.stop

    async def _drive(
        self,
        runtime: ProgramRuntime,
        code: str,
        active: ToolBatchView | None,
        answers: dict[str, JsonObject] | None,
    ) -> JsonObject | None:
        count = self.progress.settled_step
        prefix: tuple[tuple[ToolCallRecord, ToolOutcomeRecord], ...] = ()
        if count:
            history = self.history.list_calls(
                self.attempt.session_id,
                self.attempt.run.run_id,
                self.plan.identity,
                parent_call_id=self.progress.parent.tool_call_id,
            )
            prefix = ptc.settled_prefix(history, count)
        value = None
        step = 0
        # Pure computation may never yield another tool request. Enforce the run's own
        # deadline inside the interpreter without interrupting a tool's commit.
        run = self.attempt.run
        deadline = None
        if run.budget and run.budget.max_elapsed_seconds is not None:
            remaining = run.budget.max_elapsed_seconds - (now() - run.created_at).total_seconds()
            deadline = asyncio.get_running_loop().time() + remaining
        while True:
            self.attempt.check_cancelled()
            if active is None and step >= count:
                self.tools.show_activity(self.attempt, ToolBatchView((self.progress.parent,), ()))
            timer = asyncio.timeout_at(deadline)
            try:
                async with timer:
                    event = await (
                        runtime.start(code, self.submitted_at, count + int(active is not None))
                        if value is None
                        else runtime.resume(value)
                    )
            except ProgramError, ConfigError:
                raise
            except Exception as exc:
                if timer.expired():
                    raise BudgetExhausted("elapsed_time") from exc
                raise ProgramError(
                    "runtime_error", f"Program execution failed ({type(exc).__name__})."
                ) from exc
            self.attempt.check_cancelled()
            step += 1
            if isinstance(event, ToolRequest):
                if step > count and self.progress.decision:
                    raise ptc.exclusive_violation()
                ptc.validate_request(event)
            elif not isinstance(event, ProgramCompleted):
                raise ProgramError("invalid_request", "Unexpected interpreter event.")
            if step <= count:
                call, outcome = prefix[step - 1]
                ptc.match_request(step, event, call)
                value = self._project(call, outcome)
                continue
            if active:
                ptc.match_request(step, event, active.latest[0])
            if isinstance(event, ProgramCompleted):
                return ptc.final_result(event.value, self.delivered)
            self.limits.check(
                self.attempt, self.query.get_session(self.attempt.session_id), model=False
            )
            call = (
                active.latest[0]
                if active
                else self.progress.new_step(event, self.attempt.snapshot.tools.get(event.name))
            )
            committed = await self._step(call, active, answers)
            if committed is None:
                return None
            value = committed
            active = answers = None

    def _project(self, call: ToolCallRecord, outcome: ToolOutcomeRecord) -> JsonObject:
        if observation := read_observation(call, outcome):
            self.observations.append(observation)
        owned = {}
        if outcome.resource_ids:
            try:
                owned = self.history.outcome_resources(
                    self.attempt.session_id, self.attempt.run.run_id, outcome
                )
            except OSError as exc:
                raise ProgramError(
                    "missing_resource", "An observed resource is unavailable."
                ) from exc
        return ptc.project(cast(int, call.host["step"]), outcome, owned, self.delivered)

    async def _step(
        self,
        call: ToolCallRecord,
        active: ToolBatchView | None,
        answers: dict[str, JsonObject] | None,
    ) -> JsonObject | None:
        value = None
        progress = self.progress

        def publish(settlement: Settlement) -> Publication:
            nonlocal value, progress
            (actual,) = settlement.calls
            (outcome,) = settlement.results
            try:
                progress = progress.settle(
                    actual, outcome, settlement.next_activations, interrupted=settlement.interrupted
                )
                value = self._project(actual, outcome)
            except ProgramError as exc:
                progress = replace(progress, stop=exc)
            facts = replace(self.attempt.run.checkpoint, program=progress.checkpoint())
            return Publication(facts, (), settlement.changes[0], settlement.results)

        result = await self.tools.execute(
            self.attempt,
            (call,),
            publish,
            active=active,
            answers=answers,
            permitted=None if call.host.get("exclusive") else ("serial", "parallel"),
        )
        self.progress = progress
        self._check_stop()
        if result.suspended:
            return None
        assert value is not None
        return value

    def _abandon_step(self, active: ToolBatchView, error: ProgramError) -> None:
        (call,) = active.latest
        facts = replace(
            self.attempt.run.checkpoint, program=replace(self.progress, stop=error).checkpoint()
        )
        self.tools.commit_group(
            self.attempt,
            ToolBatchView((interrupted_call(call),), ()),
            Publication(facts, (), (), ()),
            record=True,
        )

    def _publish(
        self, parent: ToolCallRecord, result: JsonObject | None = None
    ) -> DriverToolResult:
        self.attempt.check_cancelled()
        observations = (parent.outcome(result),) if result is not None else ()
        batch = ToolBatchView((parent,), observations)
        results = batch.results()
        receipt = tool_receipt(parent, results[0], self.plan.turn_id)
        if result is not None and self.observations:
            receipt = replace(receipt, meta=MessageMeta(session_observations=self.observations))
        facts = self.plan.advance(self.attempt.run.checkpoint, len(self.plan.calls))
        return self.tools.commit_group(
            self.attempt, batch, Publication(facts, (receipt,), (), results), record=True
        )

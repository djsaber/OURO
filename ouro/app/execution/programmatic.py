"""Advance one admitted program. The interpreter never owns a tool or an approval."""

from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import cast

from ouro.app.context.programmatic import ProgramDirectory
from ouro.kernel import program as ptc
from ouro.kernel.driver import DriverToolResult
from ouro.kernel.errors import ConfigError, ConflictError
from ouro.kernel.ports.tools import ProgramCompleted, ProgramRuntime, ToolRequest
from ouro.kernel.program import ProgramError
from ouro.kernel.submission import Submission, interrupted_call, tool_receipt
from ouro.kernel.tool import ToolBatchView, ToolCallRecord, ToolOutcomeRecord, diagnostic
from ouro.kernel.values import JsonObject

from .attempt import RunAttempt
from .limits import RunLimits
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
        tools: ToolBatchExecutor,
        limits: RunLimits,
        programs: Callable[[], ProgramRuntime],
    ) -> None:
        self.attempt = attempt
        self.plan = plan
        self.tools = tools
        self.limits = limits
        self.programs = programs
        self.parent = ptc.program_parent(plan, self.progress)
        self.delivered: dict[str, ptc.DeliveredResource] = {}

    @property
    def progress(self) -> JsonObject:
        return cast(JsonObject, (self.attempt.run.checkpoint or {})["program"])

    def _check_limits(self) -> None:
        self.limits.check(
            self.attempt, self.tools.query.get_session(self.attempt.session_id), model=False
        )

    async def execute(
        self, active: ToolBatchView | None, answers: dict[str, JsonObject] | None
    ) -> DriverToolResult:
        self._check_limits()
        if active:
            (current,) = active.latest
            if (
                current.host.get("submission_id") != self.plan.identity
                or current.host.get("parent_call_id") != self.parent.tool_call_id
            ):
                raise ConflictError("active step belongs to another program")
        try:
            self._check_stop()
            if active:
                # No replay is necessary to park a wait or close a known interruption.
                event = (answers or {}).get(current.tool_call_id)
                settling = (self.attempt.run.checkpoint or {}).get("settling_batch_id")
                if settling or not ptc.needs_replay(current, event):
                    await self._step(current, active, answers)
                    return DriverToolResult(True)
            if self.progress["contract"] != ptc.CONTRACT:
                raise ProgramError("incompatible_contract", "Program execution contract changed.")
            code = ptc.program_source(self.parent)
            async with aclosing(self.programs()) as runtime:
                result = await self._drive(runtime, code, active, answers)
            if result is None:
                return DriverToolResult(True)
        except ProgramError as exc:
            if active:
                remaining = self.tools.query.get_active_tool_batch(
                    self.attempt.session_id, self.attempt.run.run_id
                )
                if remaining:
                    if remaining.latest[0].status == "completed":
                        exc = ProgramError(
                            exc.code, f"{exc} Active result recorded. Session changes not applied."
                        )
                    self._abandon_step(remaining, exc)
            return self._publish(ptc.stopped_parent(self.parent, self.progress, exc))
        return self._publish(replace(self.parent, status="completed"), result)

    def _check_stop(self) -> None:
        stop = self.progress.get("stop")
        if isinstance(stop, dict):
            raise ProgramError(str(stop["code"]), str(stop["message"]))

    async def _drive(
        self,
        runtime: ProgramRuntime,
        code: str,
        active: ToolBatchView | None,
        answers: dict[str, JsonObject] | None,
    ) -> JsonObject | None:
        count = cast(int, self.progress["settled_step"])
        prefix: tuple[tuple[ToolCallRecord, ToolOutcomeRecord], ...] = ()
        if count:
            history = self.tools.history.list_calls(
                self.attempt.session_id,
                self.attempt.run.run_id,
                self.plan.identity,
                parent_call_id=self.parent.tool_call_id,
            )
            prefix = ptc.settled_prefix(history, count)
        value = None
        step = 0
        # Rebuild the logical total once from the bytes actually exchanged, including imports.
        used = 0
        while True:
            self.attempt.check_cancelled()
            try:
                event = await (
                    runtime.start(code, ptc.LIMITS) if value is None else runtime.resume(value)
                )
            except ProgramError as exc:
                if exc.code == "step_limit" and step >= count and self.progress.get("decision"):
                    raise ptc.exclusive_violation() from exc
                raise
            except ConfigError:
                raise
            except Exception as exc:
                raise ProgramError(
                    "runtime_error", f"Program execution failed ({type(exc).__name__})."
                ) from exc
            self.attempt.check_cancelled()
            step += 1
            if isinstance(event, ToolRequest):
                if step > count and self.progress.get("decision"):
                    raise ptc.exclusive_violation()
                size = ptc.request_bytes(event)
            elif not isinstance(event, ProgramCompleted):
                raise ProgramError("invalid_request", "Unexpected interpreter event.")
            if step <= count:
                call, outcome = prefix[step - 1]
                ptc.match_request(step, event, call)
                value = self._project(call, outcome)
                used = ptc.charge(used, size + len(ptc.encode(value)))
                continue
            if active:
                ptc.match_request(step, event, active.latest[0])
            if isinstance(event, ProgramCompleted):
                return ptc.final_result(event.value, self.delivered)
            if step > ptc.LIMITS.steps:
                raise ProgramError("step_limit", f"Program exceeds {ptc.LIMITS.steps} steps.")
            try:
                ptc.charge(used, size)
            except ProgramError as exc:
                raise ProgramError(exc.code, f"Step {step} was not dispatched. {exc}") from exc
            self._check_limits()
            call = (
                active.latest[0]
                if active
                else ptc.new_step(
                    self.parent, self.progress, event, self.attempt.snapshot.tools.get(event.name)
                )
            )
            committed = await self._step(call, active, answers, size, used)
            if committed is None:
                return None
            used = cast(int, self.progress["exchange_bytes"])
            value = committed
            active = answers = None

    def _project(self, call: ToolCallRecord, outcome: ToolOutcomeRecord) -> JsonObject:
        owned = {}
        if outcome.resource_ids:
            try:
                owned = self.tools.history.outcome_resources(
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
        size: int = 0,
        used: int = 0,
    ) -> JsonObject | None:
        value = None

        def publish(settlement: Settlement) -> Publication:
            nonlocal value
            progress = self.progress.copy()
            (actual,) = settlement.calls
            (outcome,) = settlement.results
            try:
                if settlement.interrupted:
                    raise ProgramError(
                        "settlement_interrupted",
                        f"Step {actual.host['step']} ({actual.tool_name[:100]}). "
                        "Settlement interrupted. Session changes not applied. "
                        "External hook effects unknown.",
                    )
                if actual.status != "completed":
                    reason = str(actual.host.get("error_code", actual.status))
                    detail = (
                        "Outcome unknown. Verify before repeating."
                        if actual.status == "unknown_outcome"
                        else "No further tools executed."
                    )
                    raise ProgramError(
                        reason,
                        f"Step {actual.host['step']} ({actual.tool_name[:100]}) "
                        f"stopped ({reason}). {detail}",
                    )
                progress.update(
                    settled_step=actual.host["step"],
                    mode_activations=list(settlement.next_activations),
                )
                if actual.host.get("exclusive"):
                    progress["decision"] = ptc.committed_decision(actual, outcome)
                value = self._project(actual, outcome)
                progress["exchange_bytes"] = ptc.charge(used, size + len(ptc.encode(value)))
            except ProgramError as exc:
                progress["stop"] = exc.checkpoint()
            facts = (self.attempt.run.checkpoint or {}) | {"program": progress}
            return Publication(facts, (), settlement.changes[0], settlement.results)

        result = await self.tools.execute(
            self.attempt,
            (call,),
            publish,
            active=active,
            answers=answers,
            permitted=None if call.host.get("exclusive") else ("serial", "parallel"),
        )
        self._check_stop()
        if result.suspended:
            return None
        assert value is not None
        return value

    def _abandon_step(self, active: ToolBatchView, error: ProgramError) -> None:
        (call,) = active.latest
        facts = (self.attempt.run.checkpoint or {}) | {
            "program": self.progress | {"stop": error.checkpoint()}
        }
        self.tools.commit_group(
            self.attempt, active, Publication(facts, (), (), ()), calls=(interrupted_call(call),)
        )

    def _publish(
        self, parent: ToolCallRecord, result: JsonObject | None = None
    ) -> DriverToolResult:
        self.attempt.check_cancelled()
        outcome = (
            ToolOutcomeRecord(*parent.key, result) if result is not None else diagnostic(parent)
        )
        receipt = tool_receipt(parent, outcome, self.plan.turn_id)
        facts = (self.attempt.run.checkpoint or {}) | {"phase": "after_tools", "next_index": 1}
        facts.pop("program")
        run = replace(self.attempt.run, checkpoint=facts)
        self.tools.ledger.commit_tool_batch(
            self.attempt.session_id,
            run,
            calls=(parent,),
            outcomes=(outcome,) if result is not None else (),
            complete_batch_id=parent.batch_id,
            messages=(receipt,),
        )
        self.attempt.run = run
        self.attempt.activity.set_state({"tools": [], "last_message_id": receipt.message_id})
        return DriverToolResult(False, (outcome,))

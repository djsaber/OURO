import asyncio
from dataclasses import replace
from functools import partial
from typing import Literal, cast

from ouro.app.context import ContextBuilder
from ouro.app.context.programmatic import PreparedTurn
from ouro.app.events import tool_activity
from ouro.app.extensions import HookRunner, SessionMode
from ouro.app.sessions.attachments import InputFiles
from ouro.kernel.context import RequestSettlement
from ouro.kernel.driver import DriverFinished, DriverResponse, DriverToolResult, ModelOutputRejected
from ouro.kernel.errors import ConfigError, ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.model_completion import model_completion_failure
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort
from ouro.kernel.program import RUN_CODE_TOOL_NAME, program_checkpoint
from ouro.kernel.run import TOOL_EXECUTION_FAILED, RunRecord
from ouro.kernel.session import ModeMutation, QueuedInput, select_input_batch
from ouro.kernel.submission import Submission, model_calls
from ouro.kernel.tool import ToolBatchView, ToolCallRecord, ToolOutcomeRecord, parse_tool_arguments
from ouro.kernel.values import Json, JsonObject, now

from .attempt import RunAttempt
from .limits import BudgetExhausted, RunLimits
from .programmatic import ProgramExecution, Programs
from .settlement import Publication, Settlement, publish_receipts
from .tools import ToolBatchExecutor


class ToolExecutionFailed(Exception):
    """An execution or settlement failure that stopped the whole submission."""


class TurnPipeline:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        limits: RunLimits,
        context: ContextBuilder,
        tools: ToolBatchExecutor,
        files: InputFiles,
        consumption_mode: Literal["one_by_one", "all_at_once"] = "one_by_one",
        programs: Programs | None = None,
    ) -> None:
        self.files = files
        self.programs = programs
        self.ledger = ledger
        self.query = query
        self.limits = limits
        self.context = context
        self.tools = tools
        self.consumption_mode = consumption_mode

    async def prepare_turn(
        self, attempt: RunAttempt, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> PreparedTurn:
        session = self.query.get_session(attempt.session_id)
        self.limits.check(attempt, session, model=True)
        steering = [
            item
            for item in self.query.list_queued_inputs(attempt.session_id)
            if item.mode == "steer"
        ]
        if steering:
            items = select_input_batch(
                steering,
                all_at_once=self.consumption_mode == "all_at_once",
                default_driver=attempt.run.driver_id,
            )
            messages = await self.files.messages(attempt.session_id, items)
            self.ledger.commit_turn_step(attempt.session_id, attempt.run, messages=messages)
            attempt.activity.set_state({"last_message_id": messages[-1].message_id})
            session = self.query.get_session(attempt.session_id)
        route = (attempt.run.checkpoint or {}).get("model_route")
        if isinstance(route, str):
            session = replace(session, meta=replace(session.meta, model_route=route))
        directory = (
            self.programs.directory()
            if self.programs and attempt.run.driver_id == "default"
            else None
        )
        return await self.context.prepare(
            session,
            attempt.snapshot,
            prompt=prompt,
            tools=tools,
            history=attempt.history,
            ptc=directory,
        )

    async def invoke_model(self, attempt: RunAttempt, turn: PreparedTurn) -> DriverResponse:
        prepared = turn.request
        header = prepared.header
        session_id = attempt.session_id
        meta = self.query.get_session(session_id).meta
        provider = attempt.snapshot.get_provider(header.model_route)(
            {
                "model_route": header.model_route,
                "workspace": meta.workspace,
                "reasoning": meta.reasoning,
            }
        )
        stream = attempt.activity.stream
        stream.reset(header.request_id, header.created_at)
        attempt.activity.set_state({"request_id": header.request_id})
        identity = getattr(provider, "model_identity", {})
        model_identity: JsonObject = {
            k: v for k, v in identity.items() if k in {"model_id", "endpoint_id", "provider_id"}
        }
        response_meta: JsonObject = model_identity | {"started_at": header.created_at.isoformat()}
        parts = stream.tool_parts
        continuation = None
        done = False
        attempt.rounds += 1
        attempt.run = replace(
            attempt.run,
            checkpoint=attempt.next_checkpoint()
            | {
                **model_identity,
                "phase": "request",
                "mode_activations": header.context["mode_activations"],
                "rounds": attempt.rounds,
                "request_id": header.request_id,
                "media_elided_through_seq": header.context["media_elided_through_seq"],
            },
        )
        self.ledger.commit_turn_step(session_id, attempt.run, messages=(), request_header=header)
        calls: tuple[ToolCallRecord, ...] = ()
        events = provider.stream(prepared)
        try:
            try:
                async for chunk in events:
                    attempt.check_cancelled()
                    detail = chunk.detail or {}
                    if (
                        stream.reasoning_ended_at is None
                        and stream.reasoning.tell()
                        and chunk.kind in {"text_delta", "tool_call_delta", "done"}
                    ):
                        stream.reasoning_ended_at = now()
                        response_meta["reasoning_ended_at"] = stream.reasoning_ended_at.isoformat()
                    if chunk.kind in {"text_delta", "reasoning_delta"}:
                        attempt.activity.delta(chunk.kind, chunk.text)
                    elif chunk.kind == "tool_call_delta":
                        index = detail.get("index", 0)
                        if not isinstance(index, int) or index < 0:
                            raise ModelOutputRejected("invalid tool call index")
                        entry = parts.setdefault(index, ["", "", ""])
                        for i, key in enumerate(("id_delta", "name_delta", "arguments_delta")):
                            value = detail.get(key)
                            if isinstance(value, str):
                                entry[i] += value
                        attempt.activity.publish("tool_call_delta", detail)
                    elif chunk.kind == "retry_scheduled":
                        attempt.activity.publish("retry_scheduled", detail)
                    elif chunk.kind == "continuation":
                        continuation = chunk.detail
                    elif chunk.kind == "error":
                        if (code := detail.get("error_code")) and code != TOOL_EXECUTION_FAILED:
                            attempt.run = replace(
                                attempt.run,
                                checkpoint=(attempt.run.checkpoint or {}) | {"error_code": code},
                            )
                        raise RuntimeError(chunk.text or "provider stream failed")
                    elif chunk.kind == "done":
                        response_meta.update(
                            provider_id=detail.get("provider"),
                            endpoint_id=detail.get("endpoint"),
                            model_id=detail.get("model"),
                        )
                        if isinstance(model_id := detail.get("model"), str):
                            attempt.run = replace(
                                attempt.run,
                                checkpoint=(attempt.run.checkpoint or {})
                                | {"model_id": model_id, "endpoint_id": detail.get("endpoint")},
                            )
                        header = replace(
                            header, usage=chunk.usage_entry(header, meta, attempt.run, "agent")
                        )
                        failure = model_completion_failure(
                            str(detail.get("finish_reason", "unknown")),
                            has_text=bool(stream.text.getvalue().strip()),
                            has_tool_calls=bool(parts),
                            has_reasoning=bool(
                                stream.reasoning.tell() or detail.get("has_reasoning")
                            ),
                        )
                        if failure:
                            attempt.run = replace(
                                attempt.run,
                                checkpoint=(attempt.run.checkpoint or {})
                                | {"error_code": failure.code},
                            )
                            raise RuntimeError(failure.message)
                        done = True
                        break
                if not done:
                    raise RuntimeError("provider stream ended before completion")
                offered = {d.name: d for d in prepared.tools}
                parsed: list[ToolCallRecord] = []
                for i, (identity, name, arguments) in sorted(parts.items()):
                    try:
                        args = parse_tool_arguments(arguments or "{}")
                    except ValueError as exc:
                        raise ModelOutputRejected("invalid tool arguments") from exc
                    if (
                        not identity
                        or not name
                        or not isinstance(args, dict)
                        or any(c.tool_call_id == identity for c in parsed)
                    ):
                        raise ModelOutputRejected("invalid tool call")
                    tool = offered.get(name)
                    if tool is None and prepared.restrict_tools:
                        raise ModelOutputRejected(
                            f"tool {name!r} is outside the requested tool set"
                        )
                    parsed.append(ToolCallRecord(header.request_id, identity, i, name, args))
                calls = tuple(parsed)
            finally:
                close = getattr(events, "aclose", None)
                if close:
                    await close()
        except (Exception, asyncio.CancelledError) as error:
            messages: tuple[MessageRecord, ...] = ()
            if isinstance(error, ModelOutputRejected):
                messages = (
                    MessageRecord(
                        "harness",
                        f"Model response rejected: {error}. Submit a corrected response.",
                        turn_id=header.request_id,
                    ),
                )
            elif stream.text.tell() or stream.reasoning.tell():
                messages = (
                    MessageRecord(
                        "assistant",
                        stream.text.getvalue(),
                        turn_id=header.request_id,
                        reasoning_text=stream.reasoning.getvalue(),
                        meta={"incomplete": True},
                    ),
                )
            self.ledger.commit_turn_step(
                session_id,
                attempt.run,
                messages=messages,
                request_header=RequestSettlement(
                    header.request_id,
                    header.usage,
                    messages[-1].message_id
                    if messages and messages[-1].role == "assistant"
                    else None,
                    interrupted=True,
                ),
            )
            stream.reset()
            state: JsonObject = {"request_id": None}
            if messages:
                state["last_message_id"] = messages[-1].message_id
            attempt.activity.set_state(state)
            raise
        text = stream.text.getvalue()
        blocks: list[JsonObject] = [{"type": "text", "text": text}] if text else []
        blocks.extend(
            {
                "type": "tool_call",
                "name": c.tool_name,
                "tool_call_id": c.tool_call_id,
                "arguments": c.arguments,
                "index": c.seq,
            }
            for c in calls
        )
        msg = MessageRecord(
            "assistant",
            blocks if calls else text,
            turn_id=header.request_id,
            reasoning_text=stream.reasoning.getvalue(),
            continuation=continuation,
            meta={"model_response": response_meta},
        )
        submission: JsonObject = {}
        if calls:
            plan = Submission.admit(
                calls,
                offered,
                self.tools.concurrency,
                message=msg,
            )
            if turn.offered and len(calls) == 1 and calls[0].tool_name == RUN_CODE_TOOL_NAME:
                submission = program_checkpoint(
                    plan,
                    turn.offered,
                    tuple(cast(list[str], header.context["mode_activations"])),
                )
            else:
                submission = plan.checkpoint()
            calls = plan.calls
            for block, call in zip(blocks[-len(calls) :], calls, strict=True):
                block["batch_id"] = call.batch_id
        accepted = replace(
            attempt.run,
            checkpoint=(attempt.run.checkpoint or {})
            | submission
            | {
                "phase": "model_tools" if calls else "assistant",
                "usage_available": header.usage is not None,
                "rounds": attempt.rounds,
                "message_id": msg.message_id,
            },
        )
        self.ledger.commit_turn_step(
            session_id,
            accepted,
            messages=(msg,),
            request_header=RequestSettlement(
                header.request_id, header.usage, msg.message_id, interrupted=False
            ),
        )
        attempt.run = accepted
        stream.reset()
        attempt.activity.set_state(
            {
                "request_id": None,
                "last_message_id": msg.message_id,
                "tools": tool_activity(ToolBatchView(plan.group(0), ()), accepted.checkpoint)
                if calls
                else [],
            }
        )
        return DriverResponse(header.request_id, text, calls)

    def response_message(self, attempt: RunAttempt) -> MessageRecord:
        identity = (attempt.run.checkpoint or {}).get("message_id")
        if isinstance(identity, str):
            page = self.query.list_messages(attempt.session_id, message_id=identity)
            for message in page.messages:
                if message.run_id == attempt.run.run_id and message.role == "assistant":
                    return message
        raise ConflictError("response checkpoint does not match this run")

    async def execute_tool_batch(
        self,
        attempt: RunAttempt,
        calls: tuple[ToolCallRecord, ...],
        checkpoint: Json,
        *,
        answers: dict[str, JsonObject] | None = None,
        programmatic: bool = False,
        recovering: bool = False,
    ) -> DriverToolResult:
        try:
            return await self._groups(attempt, calls, checkpoint, answers, programmatic, recovering)
        except BudgetExhausted, ConfigError:
            raise
        except Exception as exc:
            raise ToolExecutionFailed(str(exc)) from exc

    async def _groups(
        self,
        attempt: RunAttempt,
        calls: tuple[ToolCallRecord, ...],
        driver: Json,
        answers: dict[str, JsonObject] | None,
        programmatic: bool,
        recovering: bool,
    ) -> DriverToolResult:
        sid, rid = attempt.session_id, attempt.run.run_id
        active = self.query.get_active_tool_batch(sid, rid)
        facts = attempt.run.checkpoint or {}
        if programmatic:
            if not calls:
                return DriverToolResult(False)
            session = self.query.get_session(sid)
            plan = Submission.admit(
                calls,
                attempt.snapshot.tools,
                self.tools.concurrency,
            )
            facts = attempt.next_checkpoint() | plan.checkpoint(
                activations=[m.activation_id for m in session.modes.modes]
            )
        elif facts.get("tool_protocol") == 2:
            if recovering or "program" in facts:
                message = self.response_message(attempt) if facts["producer"] == "model" else None
                plan = Submission.restore(facts, message)
            else:
                data = cast(JsonObject, facts["submission"])
                plan = Submission(str(data["id"]), str(data["turn_id"]), "model", calls)
        else:
            # Unversioned exchanges retain their original single batch and attempt numbers.
            if active:
                if facts.get("phase") != "tools":
                    raise ConflictError("unknown outcome without a tool checkpoint")
                calls = active.latest
            elif facts.get("phase") == "model_tools":
                calls = model_calls(self.response_message(attempt))
            if not calls:
                raise ConflictError("missing legacy tool submission")
            plan = Submission(
                calls[0].batch_id, calls[0].batch_id, str(facts.get("producer", "model")), calls
            )
        if facts.get("phase") != "tools" or programmatic:
            pending = replace(attempt.run, checkpoint=facts | {"phase": "tools", "driver": driver})
            self.ledger.commit_turn_step(sid, pending, messages=())
            attempt.run = pending
        if "program" in facts:
            if self.programs is None or attempt.run.driver_id != "default":
                raise ConflictError("program runtime unavailable for this run")
            return await ProgramExecution(
                attempt, plan, self.tools, self.limits, self.programs.runtime
            ).execute(active, answers)
        start = int(cast(int, facts.get("next_index", 0)))
        results: list[ToolOutcomeRecord] = []
        if start:
            results.extend(self.tools.committed(attempt, plan.identity, plan.calls[:start]))
        while start < len(plan.calls):
            group = plan.group(start)
            self.limits.check(attempt, self.query.get_session(sid), model=False)
            end = start + len(group)
            result = await self.tools.execute(
                attempt,
                group,
                partial(self._publish, attempt, plan, end),
                active=active,
                answers=answers,
                permitted=plan.permitted_behaviors(len(group))
                if facts.get("tool_protocol") == 2
                else None,
            )
            if result.suspended:
                return result
            results.extend(result.results)
            if len(results) == len(plan.calls):
                return DriverToolResult(False, tuple(results))
            active = None
            answers = None
            start = end
        raise ConflictError("tool progress is outside the submission")

    def _publish(
        self,
        attempt: RunAttempt,
        plan: Submission,
        end: int,
        settlement: Settlement,
    ) -> Publication:
        facts = (attempt.run.checkpoint or {}).copy()
        skipped: tuple[ToolCallRecord, ...] = ()
        if settlement.stop and end < len(plan.calls):
            reason = (
                "settlement was interrupted"
                if settlement.interrupted
                else "a previous tool outcome is unknown"
            )
            facts["skipped"] = f"Tool not executed because {reason}."
            skipped = self._skipped(plan, end, str(facts["skipped"]))
        if facts.get("tool_protocol") == 2:
            facts["next_index"] = end
        if end == len(plan.calls) or skipped:
            facts["phase"] = "after_tools"
        publication = publish_receipts(
            settlement,
            plan.turn_id,
            attempt.run.driver_id if plan.producer == "driver" else None,
            facts,
            ToolBatchView(skipped, ()),
        )
        if facts.get("tool_protocol") != 2:
            facts["results"] = [
                {
                    "id": o.tool_call_id,
                    "batch": o.batch_id,
                    "attempt": o.attempt,
                    "result": o.result,
                    "is_error": o.is_error,
                }
                for o in publication.results
            ]
        return publication

    @staticmethod
    def _skipped(plan: Submission, end: int, reason: str) -> tuple[ToolCallRecord, ...]:
        return tuple(
            replace(c.with_host(diagnostic=reason), status="aborted") for c in plan.calls[end:]
        )

    def committed_results(self, attempt: RunAttempt) -> tuple[ToolOutcomeRecord, ...]:
        facts = attempt.run.checkpoint or {}
        if facts.get("tool_protocol") == 2:
            message = self.response_message(attempt) if facts["producer"] == "model" else None
            plan = Submission.restore(facts, message)
            end = cast(int, facts["next_index"])
            results = self.tools.committed(attempt, plan.identity, plan.calls[:end])
            if "skipped" in facts:
                suffix = self._skipped(plan, end, str(facts["skipped"]))
                results += ToolBatchView(suffix, ()).results()
            if len(results) != len(plan.calls):
                raise ConflictError("incomplete tool history")
            return results
        rows = facts.get("results")
        return (
            tuple(
                ToolOutcomeRecord(str(r["batch"]), str(r["id"]), int(n), v, bool(r.get("is_error")))
                for r in rows
                if isinstance(r, dict)
                and isinstance(n := r.get("attempt"), int)
                and isinstance(v := r.get("result"), dict)
            )
            if isinstance(rows, list)
            else ()
        )

    async def may_finish(self, attempt: RunAttempt, response_id: str, text: str) -> bool:
        session = self.query.get_session(attempt.session_id)
        allowed = True
        feedback = []
        async for _, decision in HookRunner().decisions(
            attempt.snapshot,
            "on_turn_complete",
            session,
            {"response_id": response_id, "text": text},
        ):
            if decision.get("allow_finish") is False:
                allowed = False
                if isinstance(reason := decision.get("feedback"), str) and reason.strip():
                    feedback.append(reason)
        if not allowed:
            attempt.check_cancelled()
            attempt.run = replace(
                attempt.run, checkpoint=(attempt.run.checkpoint or {}) | {"phase": "continue"}
            )
            messages = (
                (MessageRecord("harness", "\n\n".join(feedback), turn_id=response_id),)
                if feedback
                else ()
            )
            self.ledger.commit_turn_step(attempt.session_id, attempt.run, messages=messages)
            return False
        return not any(
            item.mode == "steer" for item in self.query.list_queued_inputs(attempt.session_id)
        )

    async def settle_run(
        self,
        attempt: RunAttempt,
        final: DriverFinished | None = None,
        terminal: RunRecord | None = None,
    ) -> None:
        completed = terminal or attempt.run.transition("completed")
        session = self.query.get_session(attempt.session_id)
        followup = None
        changes: list[ModeMutation] = []
        facts = attempt.run.checkpoint or {}
        count = facts.get("tool_count", 0)
        if completed.termination_reason == "aborted":
            active = self.query.get_active_tool_batch(
                attempt.session_id, completed.run_id, include_outcomes=False
            )
            if active:
                count = (count if isinstance(count, int) else 0) + active.started_count
        decisions = HookRunner().decisions(
            attempt.snapshot,
            "on_run_finished",
            session,
            {
                "status": completed.status,
                "automatic": facts.get("automatic", False),
                "tool_count": count,
                "usage_available": facts.get("usage_available", False),
                "mode_activations": facts.get("mode_activations", []),
                "termination_reason": completed.termination_reason,
                "run_id": attempt.run.run_id,
            },
        )
        try:
            async for hook, decision in decisions:
                changes.extend(
                    SessionMode.edits(
                        attempt.snapshot, session, hook.owner_id, decision.get("edits")
                    )
                )
                payload = decision.get("next_input")
                if isinstance(payload, dict):
                    if followup:
                        raise ConflictError("multiple hooks requested continuation")
                    followup = QueuedInput(
                        payload | {"automatic": True},
                        source="plugin",
                        history_epoch=session.state.history_epoch,
                        owner_activation_id=next(
                            (
                                m.activation_id
                                for m in session.modes.modes
                                if m.mode_id == hook.when_mode and m.owner_id == hook.owner_id
                            ),
                            None,
                        ),
                    )
        except Exception as error:
            if terminal is None:
                completed = replace(
                    attempt.run.transition("terminated", termination_reason="failed"),
                    error=str(error),
                )
            followup = None
            changes.clear()
        messages: tuple[MessageRecord, ...] = ()
        if completed.status == "completed" and final and final.response_id is None:
            messages = (MessageRecord("assistant", final.text),)
        if terminal is None:
            attempt.check_cancelled()
        checkpoint = completed.checkpoint or {}
        if checkpoint and completed.status == "completed":
            checkpoint = checkpoint.copy()
            for key in (
                "results",
                "submission",
                "tool_protocol",
                "next_index",
                "skipped",
                "program",
            ):
                checkpoint.pop(key, None)
            completed = replace(completed, checkpoint=checkpoint)
        self.ledger.finish_run(
            attempt.session_id,
            completed,
            next_input=followup,
            messages=messages,
            mode_updates=tuple(changes),
        )
        attempt.run = self.query.get_run(attempt.session_id, completed.run_id)
        if completed.termination_reason == "failed":
            attempt.activity.publish(
                "run_failed",
                {
                    "error": completed.error,
                    "error_code": (completed.checkpoint or {}).get("error_code"),
                },
            )
        attempt.activity.set_state(
            {
                "status": "failed" if completed.termination_reason == "failed" else "idle",
                "active_run_id": None,
                "reason": None,
                "tools": [],
                "last_message_id": messages[-1].message_id
                if messages
                else self.query.get_session(attempt.session_id).state.last_message_id,
            }
        )

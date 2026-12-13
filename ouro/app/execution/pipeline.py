import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Literal

from ouro.app.context import ContextBuilder
from ouro.app.events import tool_activity
from ouro.app.extensions import HookRunner, SessionMode
from ouro.app.sessions.attachments import InputFiles
from ouro.kernel.context import PreparedRequest, RequestSettlement
from ouro.kernel.driver import DriverFinished, DriverResponse, DriverToolResult, ModelOutputRejected
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.model_completion import model_completion_failure
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort, UsageLedgerPort
from ouro.kernel.run import RunRecord
from ouro.kernel.session import ModeMutation, QueuedInput, SessionSnapshot, select_input_batch
from ouro.kernel.tool import ToolBatchView, ToolCallRecord, parse_tool_arguments
from ouro.kernel.values import Json, JsonObject, now

from .attempt import RunAttempt
from .tools import ToolBatchExecutor


class BudgetExhausted(Exception):
    """A durable model boundary reached a configured run limit."""


class TurnPipeline:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        usage: UsageLedgerPort,
        context: ContextBuilder,
        tools: ToolBatchExecutor,
        files: InputFiles,
        consumption_mode: Literal["one_by_one", "all_at_once"] = "one_by_one",
        root_limit: Callable[[SessionSnapshot, RunRecord], str | None] = lambda session, run: None,
    ) -> None:
        self.files = files
        self.root_limit = root_limit
        self.ledger = ledger
        self.query = query
        self.usage = usage
        self.context = context
        self.tools = tools
        self.consumption_mode = consumption_mode

    async def prepare_turn(
        self, attempt: RunAttempt, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> PreparedRequest:
        session = self.query.get_session(attempt.session_id)
        if root_reason := self.root_limit(session, attempt.run):
            raise BudgetExhausted(root_reason)
        if attempt.run.budget:
            totals = self.usage.query_run_usage(attempt.run.run_id)
            reason = attempt.run.budget.exceeded_reason(
                next_model_round=attempt.rounds + 1,
                input_tokens=totals.input_tokens,
                output_tokens=totals.output_tokens,
                elapsed_seconds=(now() - attempt.run.created_at).total_seconds(),
            )
            if reason:
                raise BudgetExhausted(reason)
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
        return await self.context.prepare(
            session, attempt.snapshot, prompt=prompt, tools=tools, history=attempt.history
        )

    async def invoke_model(self, attempt: RunAttempt, prepared: PreparedRequest) -> DriverResponse:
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
        model_identity: JsonObject = getattr(provider, "model_identity", {})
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
                        if code := detail.get("error_code"):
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
                    admission: JsonObject = (
                        {
                            "binding": tool.binding,
                            "mode_activations": header.context["mode_activations"],
                        }
                        if tool
                        else {"unavailable": True}
                    )
                    parsed.append(
                        ToolCallRecord(
                            header.request_id, identity, i, name, args, interaction=admission
                        )
                    )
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
                "admission": c.interaction,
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
        attempt.run = replace(
            attempt.run,
            checkpoint=(attempt.run.checkpoint or {})
            | {
                "phase": "model_tools" if calls else "assistant",
                "usage_available": header.usage is not None,
                "rounds": attempt.rounds,
                "message_id": msg.message_id,
            },
        )
        self.ledger.commit_turn_step(
            session_id,
            attempt.run,
            messages=(msg,),
            request_header=RequestSettlement(
                header.request_id, header.usage, msg.message_id, interrupted=False
            ),
        )
        stream.reset()
        attempt.activity.set_state(
            {
                "request_id": None,
                "last_message_id": msg.message_id,
                "tools": tool_activity(ToolBatchView(calls, ())),
            }
        )
        return DriverResponse(header.request_id, text, calls)

    async def execute_tool_batch(
        self,
        attempt: RunAttempt,
        calls: tuple[ToolCallRecord, ...],
        checkpoint: Json,
        *,
        answers: dict[str, JsonObject] | None = None,
        programmatic: bool = False,
    ) -> DriverToolResult:
        return await self.tools.execute(
            attempt, calls, checkpoint, answers=answers, programmatic=programmatic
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
        decisions = HookRunner().decisions(
            attempt.snapshot,
            "on_run_finished",
            session,
            {
                "status": completed.status,
                "automatic": facts.get("automatic", False),
                "tool_count": facts.get("tool_count", 0),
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
        if "results" in checkpoint and (
            completed.status == "completed" or completed.termination_reason == "aborted"
        ):
            checkpoint = checkpoint.copy()
            checkpoint.pop("results")
            completed = replace(completed, checkpoint=checkpoint)
        self.ledger.finish_run(
            attempt.session_id,
            completed,
            next_input=followup,
            messages=messages,
            mode_updates=tuple(changes),
        )
        attempt.run = completed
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
                else session.state.last_message_id,
            }
        )

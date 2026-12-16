"""Advance a single durable batch and settle its actual observations."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace

from ouro.app.events import tool_activity
from ouro.app.extensions import HookRunner
from ouro.kernel.driver import DriverToolResult
from ouro.kernel.errors import (
    ConflictError,
    ToolNotDispatched,
    ToolResultContractError,
    UnknownToolOutcome,
)
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort, ToolHistoryPort
from ouro.kernel.ports.tools import ToolRuntimePort, ToolWait
from ouro.kernel.redaction import redact_text
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import (
    ToolBatchView,
    ToolCallRecord,
    ToolDefinition,
    ToolOutcomeRecord,
    primary_tool_wait,
    same_json,
)
from ouro.kernel.values import JsonObject, now

from .attempt import RunAttempt
from .settlement import Publication, Settlement, settle


class ToolBatchExecutor:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        runtime: ToolRuntimePort,
        history: ToolHistoryPort,
        *,
        max_concurrency: int | None = None,
        argument_error: Callable[[ToolDefinition, JsonObject], str | None] = lambda d, args: None,
    ) -> None:
        self.ledger = ledger
        self.query = query
        self.runtime = runtime
        self.history = history
        self.argument_error = argument_error
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self.concurrency = max_concurrency or 64
        self.slots = asyncio.Semaphore(self.concurrency)

    def committed(
        self, attempt: RunAttempt, submission_id: str, prefix: tuple[ToolCallRecord, ...]
    ) -> tuple[ToolOutcomeRecord, ...]:
        history = self.history.list_calls(attempt.session_id, attempt.run.run_id, submission_id)
        calls = history.latest[: len(prefix)]
        if [c.key for c in calls] != [c.key for c in prefix] or any(
            c.status not in {"completed", "failed", "aborted", "unknown_outcome"} for c in calls
        ):
            raise ConflictError("tool history does not match committed prefix")
        return ToolBatchView(calls, history.outcomes).results()

    def persist(
        self,
        attempt: RunAttempt,
        calls: tuple[ToolCallRecord, ...] = (),
        outcomes: tuple[ToolOutcomeRecord, ...] = (),
    ) -> None:
        self.ledger.commit_tool_batch(
            attempt.session_id, attempt.run, calls=calls, outcomes=outcomes
        )
        batch = self.query.get_active_tool_batch(
            attempt.session_id, attempt.run.run_id, include_outcomes=False
        )
        attempt.activity.set_state({"tools": tool_activity(batch, attempt.run.checkpoint)})

    def _mark(self, attempt: RunAttempt, batch_id: str) -> None:
        checkpoint = attempt.run.checkpoint or {}
        if checkpoint.get("settling_batch_id") is None:
            marked = replace(attempt.run, checkpoint=checkpoint | {"settling_batch_id": batch_id})
            self.ledger.commit_turn_step(attempt.session_id, marked, messages=())
            attempt.run = marked

    async def execute(
        self,
        attempt: RunAttempt,
        calls: tuple[ToolCallRecord, ...],
        publish: Callable[[Settlement], Publication],
        *,
        active: ToolBatchView | None = None,
        permitted: tuple[str, ...] | None = None,
        answers: dict[str, JsonObject] | None = None,
    ) -> DriverToolResult:
        batch_id = calls[0].batch_id
        checkpoint = attempt.run.checkpoint or {}
        marker = checkpoint.get("settling_batch_id")
        if marker is not None and (marker != batch_id or active is None):
            raise ConflictError("settlement checkpoint does not match active batch")
        legacy_observed = set()
        if active is None:
            self.persist(attempt, calls)
            pending = [c for c in calls if c.status == "ready"]
        else:
            latest = active.latest
            if [c.key for c in latest] != [c.key for c in calls]:
                raise ConflictError("active batch does not match submission cursor")
            pending = []
            updates = []
            for call in latest:
                if call.status == "running":
                    if checkpoint.get("phase") != "tools":
                        raise ConflictError("unknown outcome without a tool checkpoint")
                    updates.append(
                        call.failure("interrupted", "Execution interrupted.", uncertain=True)
                    )
                elif call.status == "ready":
                    updates.append(replace(call, status="aborted"))
                elif call.status.startswith("waiting_"):
                    if call.tool_call_id in (answers or {}):
                        pending.append(call)
                elif checkpoint.get("tool_protocol") != 2:
                    legacy_observed.add(call.key)
            if updates:
                self.persist(attempt, tuple(updates))
        async with asyncio.TaskGroup() as group:
            for call in pending:
                definition = attempt.snapshot.tools.get(call.tool_name)
                if permitted and definition and definition.batch_behavior not in permitted:
                    self.persist(
                        attempt,
                        (
                            call.failure(
                                "scheduling_changed", "Scheduling changed. Submit a new request."
                            ),
                        ),
                    )
                    continue
                group.create_task(
                    self._dispatch(attempt, call, (answers or {}).get(call.tool_call_id))
                )
        attempt.check_cancelled()
        batch = self.query.get_active_tool_batch(attempt.session_id, attempt.run.run_id)
        if batch is None or batch.calls[0].batch_id != batch_id:
            raise ConflictError("missing durable tool batch")
        reason = primary_tool_wait(c.status for c in batch.latest)
        if reason:
            suspended = attempt.run.transition("suspended", suspend_reason=reason)
            self.ledger.commit_tool_batch(attempt.session_id, suspended, calls=(), outcomes=())
            attempt.run = suspended
            attempt.activity.set_state({"status": "suspended", "reason": reason})
            return DriverToolResult(True)
        settlement = await settle(
            attempt,
            self.query.get_session(attempt.session_id),
            batch,
            lambda: self._mark(attempt, batch_id),
            interrupted=marker is not None,
            legacy_observed=legacy_observed,
        )
        attempt.check_cancelled()
        publication = publish(settlement)
        self.commit_group(attempt, batch, publication)
        return DriverToolResult(False, publication.results)

    def commit_group(
        self,
        attempt: RunAttempt,
        batch: ToolBatchView,
        publication: Publication,
        *,
        calls: tuple[ToolCallRecord, ...] = (),
    ) -> None:
        facts = publication.checkpoint.copy()
        facts.pop("settling_batch_id", None)
        count = facts.get("tool_count", 0)
        facts["tool_count"] = (count if isinstance(count, int) else 0) + batch.started_count
        committed = replace(attempt.run, checkpoint=facts)
        self.ledger.commit_tool_batch(
            attempt.session_id,
            committed,
            calls=calls,
            outcomes=(),
            complete_batch_id=batch.calls[0].batch_id,
            messages=publication.messages,
            mode_updates=publication.changes,
        )
        attempt.run = committed
        state: JsonObject = {"tools": []}
        if publication.messages:
            state["last_message_id"] = publication.messages[-1].message_id
        attempt.activity.set_state(state)

    async def _dispatch(
        self, attempt: RunAttempt, call: ToolCallRecord, answer: JsonObject | None
    ) -> None:
        async with self.slots:
            attempt.check_cancelled()
            await self._invoke(attempt, call, answer)

    async def _invoke(
        self, attempt: RunAttempt, call: ToolCallRecord, answer: JsonObject | None
    ) -> None:
        def reject(code: str, message: str) -> None:
            self.persist(attempt, (call.failure(code, message),))

        definition = attempt.snapshot.tools.get(call.tool_name)
        interaction = call.interaction or {}
        if definition is None or interaction.get("unavailable"):
            reject("unavailable", f"unknown tool: {call.tool_name}")
            return
        binding = call.binding
        current = definition.binding
        legacy = not call.host
        if legacy:
            current.pop("resumable", None)
            current["effect"] = definition.effect
        if binding is not None and binding != current:
            reject("binding_changed", "pending tool binding changed")
            return
        runtime = attempt.snapshot.tool_runtime(call.tool_name) or self.runtime
        approved = interaction.get("approved") is True
        if call.status == "waiting_approval":
            if answer is None or answer.get("approved") is not True:
                reject(
                    "approval_declined", str((answer or {}).get("reason") or "approval declined")
                )
                return
            approved = True
            edited = answer.get("arguments", call.arguments)
            if not isinstance(edited, dict) or (
                call.started_at and not same_json(edited, call.arguments)
            ):
                reject("invalid_arguments", "invalid or locked tool arguments")
                return
            if not same_json(edited, call.arguments):
                call = self._edit(call, edited)
            pending = interaction.get("pending_answer")
            answer = pending if isinstance(pending, dict) else None

        session = self.query.get_session(attempt.session_id)
        gate: JsonObject = {
            "name": call.tool_name,
            "identity": definition.identity,
            "effect": definition.effect,
            "arguments": call.arguments,
        }
        approval_required = False
        async for _, decision in HookRunner().decisions(
            attempt.snapshot,
            "before_tool_call",
            session,
            gate,
        ):
            if decision.get("deny") or decision.get("permission") == "deny":
                reject("hook_denied", str(decision.get("deny") or "permission denied"))
                return
            approval_required |= decision.get("permission") == "approval"
            arguments = decision.get("arguments")
            if isinstance(arguments, dict) and not same_json(arguments, call.arguments):
                if call.started_at:
                    reject("locked_arguments", "a started call cannot change its arguments")
                    return
                gate["arguments"] = arguments
                approval_required |= approved
                approved = False
                call = self._edit(call, arguments)
        attempt.check_cancelled()
        if invalid := self.argument_error(definition, call.arguments):
            reject("invalid_arguments", invalid)
            return
        session = self.query.get_session(attempt.session_id)
        permission = runtime.permission(session, call, definition)
        if permission == "deny":
            reject("permission_denied", "permission denied")
            return
        action = str(
            call.host.get("action")
            or (
                "answer"
                if call.started_at
                and not definition.resumable
                and (call.status == "waiting_user" or answer and answer.get("kind") == "answer")
                else "resume"
                if call.started_at
                else "execute"
            )
        )
        interaction = (call.interaction or {}).copy()
        if legacy or binding is None:
            interaction["binding"] = definition.binding
        if (permission == "approval" or approval_required) and not approved:
            if session.meta.interaction_mode != "unattended":
                waiting = replace(call, interaction=interaction).wait(
                    "waiting_approval", action, {"pending_answer": answer}
                )
                self.persist(attempt, (waiting,))
                return
            approved = True
            interaction["approval"] = {"resolved_by": "host_policy", "resolver_id": "ouro.afk"}
        interaction.pop("pending_answer", None)
        if approved:
            interaction["approved"] = True
        call = replace(call, interaction=interaction)
        if call.wait_id:
            call = call.with_host(wait_id=None)
        if not call.host:
            call = call.with_host()
        if action == "answer":
            if answer is None or answer.get("kind") != "answer" or "value" not in answer:
                reject("input_unavailable", "UserInputUnavailable")
                return
            value = answer["value"]
            text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            )
            self._record_return(
                attempt,
                call,
                ToolOutcomeRecord(*call.key, {"content": text, "structured": {"answer": value}}),
            )
            return
        running = replace(call, status="running", started_at=call.started_at or now())
        self.persist(attempt, (running,))
        result = await self._enter(
            attempt, session, runtime, running, answer, prior=bool(call.started_at)
        )
        if isinstance(result, ToolWait):
            # Only interaction payload fields cross the runtime boundary.
            data = {
                k: v
                for k, v in result.interaction.items()
                if k in {"request", "question", "delegation_id", "owner_activation_id"}
            }
            action = (
                "answer"
                if result.status == "waiting_user" and not definition.resumable
                else "resume"
            )
            waiting = running.wait(result.status, action, data)
            if result.status == "waiting_user" and session.meta.interaction_mode == "unattended":
                attempt.activity.publish(
                    "ask_user_requested",
                    {
                        "interaction_mode": "unattended",
                        "will_suspend": False,
                        "request": data,
                    },
                )
                if (
                    not definition.resumable
                    or not definition.supports_unattended
                    or (answer and answer.get("kind") == "unattended")
                ):
                    self.persist(
                        attempt, (running.failure("input_unavailable", "UserInputUnavailable"),)
                    )
                    return
                await self._invoke(
                    attempt,
                    waiting,
                    {
                        "kind": "unattended",
                        "resolved_by": "host_policy",
                        "resolver_id": "ouro.afk",
                        "reason": "No interactive user is available.",
                    },
                )
            else:
                self._record_return(attempt, running, waiting)
        elif result is not None:
            self._record_return(attempt, running, result)

    @staticmethod
    def _edit(call: ToolCallRecord, arguments: JsonObject) -> ToolCallRecord:
        saved = call.with_host(
            original_arguments=call.host.get("original_arguments", call.arguments)
        )
        return replace(saved, arguments=arguments)

    def _record_return(
        self,
        attempt: RunAttempt,
        running: ToolCallRecord,
        result: ToolOutcomeRecord | ToolCallRecord,
    ) -> None:
        try:
            if isinstance(result, ToolOutcomeRecord):
                if "decision_summary" in result.result:
                    payload = result.result.copy()
                    summary = payload.pop("decision_summary")
                    result = replace(result, result=payload)
                    if (
                        running.host.get("exclusive")
                        and isinstance(summary, str)
                        and len(summary) <= 512
                    ):
                        running = running.with_host(decision_summary=summary)
                self.persist(attempt, (replace(running, status="completed"),), (result,))
            else:
                self.persist(attempt, (result,))
        except ToolResultContractError as exc:
            self.persist(attempt, (running.failure("invalid_result", str(exc), uncertain=True),))

    async def _enter(
        self,
        attempt: RunAttempt,
        session: SessionSnapshot,
        runtime: ToolRuntimePort,
        running: ToolCallRecord,
        answer: JsonObject | None,
        *,
        prior: bool,
    ) -> ToolWait | ToolOutcomeRecord | None:
        try:
            facts = attempt.run.checkpoint or {}
            submission = facts.get("submission")
            if isinstance(submission, dict):
                activations = submission.get("mode_activations", facts.get("mode_activations"))
                if activations and "mode_activations" not in (running.interaction or {}):
                    running = replace(
                        running,
                        interaction=(running.interaction or {}) | {"mode_activations": activations},
                    )
            result = await runtime.invoke(session, running, answer=answer)
            if isinstance(result, ToolWait):
                if result.status not in {"waiting_child", "waiting_user"} or not isinstance(
                    result.interaction, dict
                ):
                    raise ToolResultContractError("invalid tool wait")
                if result.status == "waiting_child" and not (
                    isinstance(result.interaction.get("delegation_id"), str)
                    and result.interaction["delegation_id"]
                ):
                    raise ToolResultContractError("missing delegation identity")
            elif (
                not isinstance(result, ToolOutcomeRecord)
                or result.key != running.key
                or not isinstance(result.result, dict)
                or type(result.is_error) is not bool
                or result.control is not None
                and (
                    not isinstance(result.control, dict)
                    or not isinstance(result.control.get("owner_id"), str)
                    or not isinstance(result.control.get("edits"), list)
                )
            ):
                raise ToolResultContractError("tool returned an invalid outcome for this call")
            return result
        except ToolNotDispatched as exc:
            failed = running.failure("not_dispatched", redact_text(str(exc)), uncertain=prior)
        except UnknownToolOutcome as exc:
            if getattr(exc, "propagate_cancel", False):
                raise asyncio.CancelledError from exc
            failed = running.failure("interrupted", redact_text(str(exc)), uncertain=True)
        except Exception as exc:
            code = (
                "invalid_result" if isinstance(exc, ToolResultContractError) else "handler_failed"
            )
            failed = running.failure(
                code, redact_text(f"{type(exc).__name__}: {exc}"), uncertain=True
            )
        self.persist(attempt, (failed,))
        return None

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace

from ouro.app.events import tool_activity
from ouro.app.extensions import HookRunner, SessionMode
from ouro.kernel.driver import DriverToolResult
from ouro.kernel.errors import ConflictError, UnknownToolOutcome
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort
from ouro.kernel.ports.tools import ToolRuntimePort, ToolWait
from ouro.kernel.session import ModeMutation
from ouro.kernel.tool import (
    ToolBatchView,
    ToolCallRecord,
    ToolDefinition,
    ToolOutcomeRecord,
    primary_tool_wait,
)
from ouro.kernel.values import Json, JsonObject, now

from .attempt import RunAttempt


class ToolBatchExecutor:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        runtime: ToolRuntimePort,
        *,
        max_concurrency: int | None = None,
        argument_error: Callable[[ToolDefinition, JsonObject], str | None] = lambda d, args: None,
    ) -> None:
        self.ledger = ledger
        self.query = query
        self.runtime = runtime
        self.argument_error = argument_error
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self.slots = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None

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
        attempt.activity.set_state({"tools": tool_activity(batch)})

    def recover(self, attempt: RunAttempt, batch: ToolBatchView) -> None:
        """Settle calls left by an interrupted executor without repeating external effects."""
        updates = []
        for call in batch.calls:
            if call.status == "running":
                if (attempt.run.checkpoint or {}).get("phase") != "tools":
                    raise ConflictError(
                        f"unknown outcome without a tool checkpoint: {call.tool_call_id}"
                    )
                updates.append(
                    replace(
                        call,
                        status="unknown_outcome",
                        interaction={
                            "error": "The external operation started, but its outcome is unknown."
                        },
                    )
                )
            elif call.status == "ready":
                updates.append(replace(call, status="aborted"))
            elif call.status in {"completed", "failed"}:
                updates.append(
                    replace(
                        call, interaction=(call.interaction or {}) | {"recovered_observation": True}
                    )
                )
        if updates:
            self.persist(attempt, tuple(updates))

    async def execute(
        self,
        attempt: RunAttempt,
        calls: tuple[ToolCallRecord, ...],
        checkpoint: Json,
        *,
        answers: dict[str, JsonObject] | None = None,
        programmatic: bool = False,
    ) -> DriverToolResult:
        if not calls:
            return DriverToolResult(False)
        batch = self.query.get_active_tool_batch(attempt.session_id, attempt.run.run_id)
        if batch is None:
            attempt.run = replace(
                attempt.run,
                checkpoint=attempt.next_checkpoint()
                | {
                    "driver": checkpoint,
                    "phase": "tools",
                    "producer": "driver" if programmatic else "model",
                },
            )
            self.persist(attempt, calls)
            batch = ToolBatchView(calls, ())
        producer = (attempt.run.checkpoint or {}).get("producer", "model")
        latest = {c.tool_call_id: c for c in batch.calls}
        ordered = sorted(latest.values(), key=lambda c: c.seq)
        mixed = len(ordered) > 1 and any(
            d.batch_behavior == "exclusive"
            for c in ordered
            if (d := attempt.snapshot.tools.get(c.tool_name))
        )
        pending = []
        for call in ordered:
            recovery = batch.recovery_state(call)
            if recovery == "observed" or call.status in {"aborted", "unknown_outcome"}:
                continue
            if call.status.startswith("waiting_"):
                if call.tool_call_id not in (answers or {}):
                    continue
            elif recovery == "unknown_outcome":
                raise ConflictError(f"unknown outcome for {call.tool_call_id}")
            pending.append(call)
        async with asyncio.TaskGroup() as group:
            for call in pending:
                group.create_task(
                    self._dispatch(attempt, call, (answers or {}).get(call.tool_call_id), mixed)
                )
        attempt.check_cancelled()
        batch = self.query.get_active_tool_batch(attempt.session_id, attempt.run.run_id)
        if batch is None:
            raise ConflictError("missing durable tool batch")
        reason = primary_tool_wait(c.status for c in batch.calls)
        if reason:
            attempt.run = attempt.run.transition("suspended", suspend_reason=reason)
            self.persist(attempt)
            attempt.activity.set_state({"status": "suspended", "reason": reason})
            return DriverToolResult(True)
        outcomes = {(o.tool_call_id, o.attempt): o for o in batch.outcomes}
        settled = sorted(batch.calls, key=lambda c: c.seq)
        results = tuple(
            ToolOutcomeRecord(
                c.batch_id,
                c.tool_call_id,
                c.attempt,
                {
                    "content": (c.interaction or {}).get(
                        "error", "Tool call interrupted before start."
                    ),
                    "structured": {c.status: True},
                },
                True,
            )
            if c.status in {"aborted", "unknown_outcome"}
            else outcomes[c.tool_call_id, c.attempt]
            for c in settled
        )
        messages = []
        changes: list[ModeMutation] = []
        session = self.query.get_session(attempt.session_id)
        for c, o in zip(settled, results, strict=True):
            refs = o.result.get("resource_refs")
            msg = MessageRecord(
                "tool_result",
                [
                    {
                        "type": "tool_result",
                        "producer": producer,
                        "started_at": c.started_at.isoformat() if c.started_at else None,
                        "driver_id": attempt.run.driver_id if producer == "driver" else None,
                        "tool_call_id": c.tool_call_id,
                        "name": c.tool_name,
                        "result": o.result,
                        "is_error": o.is_error,
                    }
                ],
                turn_id=c.batch_id,
                resource_ids=tuple(r for r in refs if isinstance(r, str))
                if isinstance(refs, list)
                else (),
            )
            messages.append(msg)
            if (c.interaction or {}).get("recovered_observation"):
                if o.control is not None:
                    messages.append(
                        MessageRecord(
                            "harness",
                            "ToolBusinessEffectsNotApplied: the tool result was recorded, "
                            "but its interrupted session changes were not applied.",
                            turn_id=c.batch_id,
                        )
                    )
                continue
            if o.control is not None:
                mutations = SessionMode.edits(
                    attempt.snapshot, session, str(o.control["owner_id"]), o.control.get("edits")
                )
                changes.extend(replace(m, after_message_id=msg.message_id) for m in mutations)
                session = replace(session, modes=session.modes.apply(mutations))
                if len(mutations) == 1 and mutations[0].replacement:
                    active_mode = next(
                        m for m in session.modes.modes if m.mode_id == mutations[0].mode_id
                    )
                    messages[-1] = replace(
                        msg,
                        meta={
                            "mode_context": f"{active_mode.activation_id}/{active_mode.revision}"
                        },
                    )
            async for hook, decision in HookRunner().decisions(
                attempt.snapshot,
                "after_tool_call",
                session,
                {"name": c.tool_name, "result": o.result, "is_error": o.is_error},
            ):
                mode, state = decision.get("mode_id"), decision.get("state")
                if isinstance(mode, str) and (state is None or isinstance(state, dict)):
                    mutation = SessionMode.mutation(
                        attempt.snapshot, session, hook.owner_id, mode, state
                    )
                    changes.append(replace(mutation, after_message_id=msg.message_id))
                    session = replace(session, modes=session.modes.apply((mutation,)))
        count = (attempt.run.checkpoint or {}).get("tool_count", 0)
        attempt.run = replace(
            attempt.run,
            checkpoint=(attempt.run.checkpoint or {})
            | {
                "tool_count": len(results) + (count if isinstance(count, int) else 0),
                "phase": "after_tools",
                "results": [
                    {
                        "id": o.tool_call_id,
                        "batch": o.batch_id,
                        "attempt": o.attempt,
                        "result": o.result,
                        "is_error": o.is_error,
                    }
                    for o in results
                ],
            },
        )
        self.ledger.commit_tool_batch(
            attempt.session_id,
            attempt.run,
            calls=(),
            outcomes=(),
            messages=tuple(messages),
            mode_updates=tuple(changes),
        )
        attempt.activity.set_state({"tools": [], "last_message_id": messages[-1].message_id})
        return DriverToolResult(False, results)

    async def _dispatch(
        self, attempt: RunAttempt, call: ToolCallRecord, answer: JsonObject | None, mixed: bool
    ) -> None:
        if self.slots is None:
            await self._invoke(attempt, call, answer, mixed)
        else:
            async with self.slots:
                await self._invoke(attempt, call, answer, mixed)

    async def _invoke(
        self, attempt: RunAttempt, call: ToolCallRecord, answer: JsonObject | None, mixed: bool
    ) -> None:
        def reject(message: str) -> None:
            self.persist(
                attempt,
                outcomes=(
                    ToolOutcomeRecord(
                        call.batch_id, call.tool_call_id, call.attempt, {"error": message}, True
                    ),
                ),
            )

        definition = attempt.snapshot.tools.get(call.tool_name)
        if mixed or definition is None or (call.interaction or {}).get("unavailable"):
            reject(
                "exclusive tool requires a single-call batch"
                if mixed
                else f"unknown tool: {call.tool_name}"
            )
            return
        interaction = call.interaction or {}
        binding = definition.binding
        if "binding" in interaction and interaction["binding"] != binding:
            reject("pending tool binding changed")
            return
        runtime = attempt.snapshot.tool_runtime(call.tool_name) or self.runtime
        approved = (
            call.status == "waiting_approval"
            and answer is not None
            and answer.get("approved") is True
        )
        if call.status in {"waiting_child", "waiting_user"}:
            approved = interaction.get("approved") is True
        if call.status == "waiting_approval":
            if not approved:
                reject(str((answer or {}).get("reason") or "approval declined"))
                return
            assert answer is not None
            edited = answer.get("arguments", call.arguments)
            if not isinstance(edited, dict):
                reject("tool arguments must be an object")
                return
            if call.started_at and edited != call.arguments:
                reject("a started call cannot change its arguments")
                return
            call = replace(call, arguments=edited)
            pending_answer = interaction.get("pending_answer")
            answer = pending_answer if isinstance(pending_answer, dict) else None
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
                reject(str(decision.get("deny") or "permission denied"))
                return
            approval_required |= decision.get("permission") == "approval"
            arguments = decision.get("arguments")
            if isinstance(arguments, dict) and arguments != call.arguments:
                gate["arguments"] = arguments
                approved = False
                call = replace(call, arguments=arguments)
        attempt.check_cancelled()
        permission = runtime.permission(
            self.query.get_session(attempt.session_id), call, definition
        )
        if permission == "deny":
            reject("permission denied")
            return
        if (permission == "approval" or approval_required) and not approved:
            if invalid := self.argument_error(definition, call.arguments):
                reject(invalid)
                return
            if session.meta.interaction_mode == "unattended":
                approved = True
                interaction = interaction | {
                    "approval": {"resolved_by": "host_policy", "resolver_id": "ouro.afk"}
                }
            else:
                self.persist(
                    attempt,
                    (
                        replace(
                            call,
                            status="waiting_approval",
                            interaction=interaction
                            | {"binding": binding, "pending_answer": answer},
                        ),
                    ),
                )
                return
        if call.status == "waiting_user" and not definition.resumable:
            if answer is None or answer.get("kind") != "answer" or "value" not in answer:
                reject("UserInputUnavailable")
                return
            value = answer["value"]
            text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            )
            self.persist(
                attempt,
                outcomes=(
                    ToolOutcomeRecord(
                        call.batch_id,
                        call.tool_call_id,
                        call.attempt,
                        {"content": text, "structured": {"answer": value}},
                    ),
                ),
            )
            return
        running = replace(
            call,
            status="running",
            started_at=call.started_at or now(),
            interaction=interaction | {"binding": binding, "approved": approved},
        )
        self.persist(attempt, (running,))
        try:
            result = await runtime.invoke(session, running, answer=answer)
            if (
                isinstance(result, ToolWait)
                and result.status == "waiting_user"
                and session.meta.interaction_mode == "unattended"
            ):
                attempt.activity.publish(
                    "ask_user_requested",
                    {
                        "interaction_mode": "unattended",
                        "will_suspend": False,
                        "request": result.interaction,
                    },
                )
                if not definition.resumable or not definition.supports_unattended:
                    reject("UserInputUnavailable")
                    return
                waiting = replace(
                    running,
                    status=result.status,
                    interaction=(running.interaction or {}) | result.interaction,
                )
                self.persist(attempt, (waiting,))
                resolution: JsonObject = {
                    "kind": "unattended",
                    "resolved_by": "host_policy",
                    "resolver_id": "ouro.afk",
                    "reason": "No interactive user is available.",
                }
                if (
                    runtime.permission(
                        self.query.get_session(attempt.session_id), waiting, definition
                    )
                    == "deny"
                ):
                    reject("permission denied")
                    return
                self.persist(attempt, (replace(waiting, status="running"),))
                result = await runtime.invoke(session, waiting, answer=resolution)
                if isinstance(result, ToolWait) and result.status == "waiting_user":
                    reject("UserInputUnavailable")
                    return
        except UnknownToolOutcome as exc:
            self.persist(
                attempt,
                (
                    replace(
                        running,
                        status="unknown_outcome",
                        interaction=interaction | {"error": str(exc)},
                    ),
                ),
            )
            return
        except Exception as exc:
            reject(str(exc))
            return
        if isinstance(result, ToolWait):
            self.persist(
                attempt,
                (
                    replace(
                        running,
                        status=result.status,
                        interaction=(running.interaction or {}) | result.interaction,
                    ),
                ),
            )
        else:
            if (result.batch_id, result.tool_call_id, result.attempt) != (
                call.batch_id,
                call.tool_call_id,
                call.attempt,
            ):
                raise ConflictError("tool returned an outcome for a different call")
            self.persist(attempt, outcomes=(result,))

"""Advance a single durable batch and settle its actual observations."""

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import replace

from ouro.app.events import tool_activity
from ouro.app.extensions import HookRunner, SessionMode
from ouro.kernel.authorization import CallAuthorization
from ouro.kernel.driver import DriverToolResult
from ouro.kernel.errors import (
    ConflictError,
    ToolNotDispatched,
    ToolResultContractError,
    UnknownToolOutcome,
)
from ouro.kernel.permissions import ReviewContext, ReviewDecision
from ouro.kernel.ports.extensions import ApprovalReviewer
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort, ToolHistoryPort
from ouro.kernel.ports.tools import ResolvedToolCall, ToolRuntimePort, ToolWait
from ouro.kernel.redaction import redact_text
from ouro.kernel.session import SessionSnapshot, SessionToolGrant
from ouro.kernel.tool import (
    ToolBatchView,
    ToolCallRecord,
    ToolDefinition,
    ToolOutcomeRecord,
    encode_file_scope,
    primary_tool_wait,
)
from ouro.kernel.values import JsonObject

from .attempt import RunAttempt
from .reviewers import (
    BUILTIN_RULES_REVIEWER_ID,
    ReviewBatchCache,
    build_full_review_context,
    build_minimal_review_context,
)
from .settlement import Publication, Settlement, settle


class ToolBatchExecutor:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        runtime: ToolRuntimePort,
        history: ToolHistoryPort,
        *,
        max_concurrency: int | Callable[[], int] | None = None,
        argument_error: Callable[[ToolDefinition, JsonObject], str | None] = lambda d, args: None,
        reviewer_settings: Callable[[], tuple[str, float]] = lambda: (
            BUILTIN_RULES_REVIEWER_ID,
            10.0,
        ),
    ) -> None:
        self.ledger = ledger
        self.query = query
        self.runtime = runtime
        self.history = history
        self.argument_error = argument_error
        self.reviewer_settings = reviewer_settings
        self._max_concurrency = 64 if max_concurrency is None else max_concurrency
        self._slots = asyncio.Condition()
        self._limit = self.concurrency
        self._running = 0

    @property
    def concurrency(self) -> int:
        source = self._max_concurrency
        limit = source() if callable(source) else source
        if limit < 1:
            raise ValueError("max_concurrency must be positive")
        return limit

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
        *,
        tool_grant: SessionToolGrant | None = None,
    ) -> None:
        self.ledger.commit_tool_batch(
            attempt.session_id, attempt.run, calls=calls, outcomes=outcomes, tool_grant=tool_grant
        )
        batch = self.query.get_active_tool_batch(
            attempt.session_id, attempt.run.run_id, include_outcomes=False
        )
        self.show_activity(attempt, batch)

    def show_activity(self, attempt: RunAttempt, batch: ToolBatchView | None) -> None:
        attempt.activity.set_state({"tools": tool_activity(batch, attempt.run.checkpoint)})

    def _mark(self, attempt: RunAttempt, batch_id: str) -> None:
        checkpoint = attempt.run.checkpoint
        if checkpoint.settling_batch_id is None:
            marked = attempt.run.with_checkpoint(checkpoint.mark_settling(batch_id))
            self.ledger.commit_turn_step(attempt.session_id, marked, messages=())
            attempt.run = marked

    def _resolve_live(
        self,
        attempt: RunAttempt,
        runtime: ToolRuntimePort,
        auth: CallAuthorization,
        definition: ToolDefinition,
        *,
        initial_session: SessionSnapshot | None = None,
    ) -> tuple[SessionSnapshot, ResolvedToolCall] | ToolCallRecord:
        session = initial_session
        if session is None:
            session = self.query.get_session(attempt.session_id)
            if drifted := auth.check_workspace(session.meta.workspace):
                return drifted
        resolved = runtime.authorize(session, auth.call, definition)
        if resolved is None:
            return auth.call.failure("binding_changed", "pending tool binding changed")
        if drifted := auth.bind_file_scope(resolved.file_scope):
            return drifted
        return session, resolved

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
        checkpoint = attempt.run.checkpoint
        marker = checkpoint.settling_batch_id
        if marker is not None and (marker != batch_id or active is None):
            raise ConflictError("settlement checkpoint does not match active batch")
        if active is None:
            self.persist(attempt, calls)
            pending = [(index, c) for index, c in enumerate(calls) if c.status == "ready"]
            batch_calls = calls
        else:
            latest = active.latest
            if [c.key for c in latest] != [c.key for c in calls]:
                raise ConflictError("active batch does not match submission cursor")
            pending = []
            updates = []
            for index, call in enumerate(latest):
                if call.status == "running":
                    if checkpoint.phase != "tools":
                        raise ConflictError("unknown outcome without a tool checkpoint")
                    updates.append(
                        call.failure("interrupted", "Execution interrupted.", uncertain=True)
                    )
                elif call.status == "ready":
                    updates.append(replace(call, status="aborted"))
                elif call.status.startswith("waiting_"):
                    if call.tool_call_id in (answers or {}):
                        pending.append((index, call))
            if updates:
                self.persist(attempt, tuple(updates))
            batch_calls = latest
        # Keep one shared count across sessions and configuration changes. Reducing
        # the limit lets existing calls finish before admitting more work.
        if pending:
            limit = self.concurrency
            async with self._slots:
                if limit > self._limit:
                    self._slots.notify_all()
                self._limit = limit
        review_cache = ReviewBatchCache(
            attempt.session_id, batch_calls, attempt.snapshot, self.query
        )
        while pending:
            async with asyncio.TaskGroup() as group:
                for index, call in pending:
                    definition = attempt.snapshot.tools.get(call.tool_name)
                    if permitted and definition and definition.batch_behavior not in permitted:
                        self.persist(
                            attempt,
                            (
                                call.failure(
                                    "scheduling_changed",
                                    "Scheduling changed. Submit a new request.",
                                ),
                            ),
                        )
                        continue
                    group.create_task(
                        self._invoke(
                            attempt,
                            call,
                            (answers or {}).get(call.tool_call_id),
                            batch_calls=batch_calls,
                            batch_index=index,
                            review_cache=review_cache,
                        )
                    )
            # A parallel batch may already have parked siblings for the same tool.
            # Recheck their original targets without manufacturing user answers.
            requested = [
                c.authority.binding
                for _, c in pending
                if answers and answers.get(c.tool_call_id, {}).get("for_session") is True
            ]
            if not requested:
                break
            grants = self.query.get_session(attempt.session_id).tool_grants
            pending = [
                (i, c)
                for i, c in enumerate(batch_calls)
                if c.tool_call_id not in (answers or {})
                and c.authority.binding in requested
                and CallAuthorization.can_release(c, grants)
            ]
            answers = None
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
        )
        attempt.check_cancelled()
        publication = publish(settlement)
        return self.commit_group(attempt, batch, publication)

    def commit_group(
        self,
        attempt: RunAttempt,
        batch: ToolBatchView,
        publication: Publication,
        *,
        record: bool = False,
    ) -> DriverToolResult:
        """Publish a durable batch, optionally recording its final rows in the same commit."""
        facts = replace(publication.checkpoint, settling_batch_id=None).add_tool_starts(
            batch.started_count
        )
        committed = replace(attempt.run, checkpoint=facts)
        self.ledger.commit_tool_batch(
            attempt.session_id,
            committed,
            calls=batch.calls if record else (),
            outcomes=batch.outcomes if record else (),
            complete_batch_id=batch.calls[0].batch_id,
            messages=publication.messages,
            mode_updates=publication.changes,
        )
        attempt.run = committed
        state: JsonObject = {"tools": []}
        if publication.messages:
            state["last_message_id"] = publication.messages[-1].message_id
        attempt.activity.set_state(state)
        return DriverToolResult(False, publication.results)

    async def _call_reviewer(
        self,
        reviewer: ApprovalReviewer,
        reviewer_id: str,
        context: ReviewContext,
        timeout_seconds: float,
    ) -> ReviewDecision:
        try:
            async with asyncio.timeout(timeout_seconds):
                decision = await reviewer.review(context)
        except TimeoutError:
            logging.getLogger(__name__).warning(
                "Approval reviewer %s timed out after %.2fs", reviewer_id, timeout_seconds
            )
            return ReviewDecision("ask", "Approval reviewer timeout.")
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Approval reviewer %s failed (%s): %s",
                reviewer_id,
                type(exc).__name__,
                redact_text(str(exc)),
            )
            return ReviewDecision("ask", "Approval reviewer failed.")
        if not isinstance(decision, ReviewDecision):
            logging.getLogger(__name__).warning(
                "Approval reviewer %s returned invalid type %s",
                reviewer_id,
                type(decision).__name__,
            )
            return ReviewDecision("ask", "Approval reviewer returned an invalid decision.")
        return decision

    async def _review(
        self,
        attempt: RunAttempt,
        session: SessionSnapshot,
        auth: CallAuthorization,
        definition: ToolDefinition,
        batch_calls: Sequence[ToolCallRecord],
        batch_index: int,
        review_cache: ReviewBatchCache,
    ) -> tuple[str, ReviewDecision]:
        attempt.check_cancelled()
        reviewer_id, timeout_seconds = self.reviewer_settings()
        reviewer = attempt.snapshot.get_approval_reviewer(reviewer_id)
        if reviewer is None:
            decision = ReviewDecision("ask", f"Approval reviewer unavailable: {reviewer_id}")
        elif reviewer.needs_context:
            context = build_full_review_context(
                session,
                auth.call,
                definition,
                auth.bound_file_scope,
                batch_calls=batch_calls,
                batch_index=batch_index,
                snapshot=attempt.snapshot,
                query=self.query,
                batch_cache=review_cache,
            )
            if context is None:
                decision = ReviewDecision(
                    "ask", "Call payload exceeds approval reviewer size limit."
                )
            else:
                decision = await self._call_reviewer(
                    reviewer, reviewer_id, context, timeout_seconds
                )
        else:
            context = build_minimal_review_context(
                session,
                auth.call,
                definition,
                auth.bound_file_scope,
                batch_index=batch_index,
            )
            decision = await self._call_reviewer(reviewer, reviewer_id, context, timeout_seconds)
        attempt.check_cancelled()
        return reviewer_id, decision

    async def _invoke(
        self,
        attempt: RunAttempt,
        call: ToolCallRecord,
        answer: JsonObject | None,
        *,
        batch_calls: Sequence[ToolCallRecord],
        batch_index: int,
        review_cache: ReviewBatchCache,
    ) -> None:
        attempt.check_cancelled()
        definition = attempt.snapshot.tools.get(call.tool_name)
        if definition is None:
            self.persist(attempt, (call.unavailable(),))
            return

        session = self.query.get_session(attempt.session_id)
        auth = CallAuthorization.begin(
            call, definition, answer, workspace=session.meta.workspace, grants=session.tool_grants
        )
        if isinstance(auth, ToolCallRecord):
            if auth.status != "waiting_approval":
                self.persist(attempt, (auth,))
            return

        runtime = attempt.snapshot.tool_runtime(call.tool_name) or self.runtime
        gate: JsonObject = {
            "name": call.tool_name,
            "identity": definition.identity,
            "effect": definition.execution_effect,
            "controls_agents": definition.controls_agents,
            "arguments": auth.call.arguments,
        }

        hook_ran = False

        def mark_hook() -> None:
            nonlocal hook_ran
            hook_ran = True

        async for _, hook in HookRunner().decisions(
            attempt.snapshot,
            "before_tool_call",
            session,
            gate,
            phase="transform",
            before_invoke=mark_hook,
        ):
            if rejected := auth.apply_transform_hook(hook):
                self.persist(attempt, (rejected,))
                return
            gate["arguments"] = auth.call.arguments
        attempt.check_cancelled()
        if invalid := self.argument_error(definition, auth.call.arguments):
            self.persist(attempt, (auth.call.failure("invalid_arguments", invalid),))
            return

        state = self._resolve_live(
            attempt, runtime, auth, definition, initial_session=None if hook_ran else session
        )
        if isinstance(state, ToolCallRecord):
            self.persist(attempt, (state,))
            return
        session, resolved = state
        gate["file_scope"] = encode_file_scope(auth.bound_file_scope)
        hook_ran = False
        async for _, hook in HookRunner().decisions(
            attempt.snapshot,
            "before_tool_call",
            session,
            gate,
            phase="guard",
            before_invoke=mark_hook,
        ):
            if rejected := auth.apply_guard_hook(hook):
                self.persist(attempt, (rejected,))
                return

        # Reuse an uninterrupted check. Hooks, reviews and slot waits may change
        # the target or policy. Direct answers also pass through this final gate.
        recheck = hook_ran or call.status != "ready"
        review: tuple[str, ReviewDecision] | None = None
        while True:
            attempt.check_cancelled()
            if recheck:
                state = self._resolve_live(attempt, runtime, auth, definition)
                if isinstance(state, ToolCallRecord):
                    self.persist(attempt, (state,))
                    return
                session, resolved = state

            outcome = auth.evaluate(resolved.requirement, session.tool_grants)
            if outcome == "deny":
                self.persist(attempt, (auth.deny(),))
                return
            if call.status == "waiting_approval" and answer is None:
                # A recheck can release the original wait, never answer or replace it.
                if outcome != "allow" or not auth.can_release(call, session.tool_grants):
                    return
            if outcome == "review":
                if review is None:
                    review = await self._review(
                        attempt, session, auth, definition, batch_calls, batch_index, review_cache
                    )
                    if review[1].decision == "allow":
                        auth.apply_review(*review)
                    recheck = True
                    continue
                # Only a still-required review can escalate its ask verdict.
                auth.apply_review(*review)
                outcome = "ask"
            if outcome == "ask":
                self.persist(attempt, (auth.settle_ask(unattended=session.meta.unattended),))
                return

            if auth.bound_file_scope is not None and auth.bound_file_scope.resolved_paths is None:
                self.persist(
                    attempt, (auth.call.failure("binding_changed", "Cannot verify file targets"),)
                )
                return

            if auth.action == "answer":
                self._deliver_answer(attempt, auth)
                return

            # Reserve immediately if possible. Never hold a slot during review.
            if self._running < self._limit:
                self._running += 1
                break
            async with self._slots:
                await self._slots.wait_for(lambda: self._running < self._limit)
            recheck = True
            review = None

        try:
            authorized = auth.authorize()
            running = authorized.call.start()
            self.persist(attempt, (running,), tool_grant=auth.requested_grant)
            result = await self._enter(
                attempt,
                resolved,
                running,
                authorized.answer,
                prior=bool(authorized.call.started_at),
            )
        finally:
            async with self._slots:
                self._running -= 1
                # A woken call can be denied or need review instead of taking the slot.
                self._slots.notify_all()

        if isinstance(result, ToolWait):
            await self._settle_wait(
                attempt,
                definition,
                running,
                authorized.answer,
                result,
                batch_calls=batch_calls,
                batch_index=batch_index,
                review_cache=review_cache,
            )
        elif result is not None:
            self._record_return(attempt, running, result)

    def _deliver_answer(self, attempt: RunAttempt, auth: CallAuthorization) -> None:
        authorized = auth.authorize()
        call, answer = authorized.call, authorized.answer
        if answer is None or answer.get("kind") != "answer" or "value" not in answer:
            self.persist(attempt, (call.failure("input_unavailable", "UserInputUnavailable"),))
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
            tool_grant=auth.requested_grant,
        )

    async def _settle_wait(
        self,
        attempt: RunAttempt,
        definition: ToolDefinition,
        running: ToolCallRecord,
        answer: JsonObject | None,
        result: ToolWait,
        *,
        batch_calls: Sequence[ToolCallRecord],
        batch_index: int,
        review_cache: ReviewBatchCache,
    ) -> None:
        # Only these fields can be published or persisted as a pending interaction.
        data = {
            k: v
            for k, v in result.interaction.items()
            if k in {"request", "question", "delegation_id", "owner_activation_id"}
        }
        if (
            result.status == "waiting_user"
            and self.query.get_session(attempt.session_id).meta.unattended
        ):
            attempt.activity.publish(
                "ask_user_requested",
                {
                    "unattended": True,
                    "will_suspend": False,
                    "request": data,
                },
            )
            if result.unattended_reply is not None:
                self._record_return(
                    attempt, running, running.outcome({"content": result.unattended_reply})
                )
                return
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
                running.wait(result.status, "resume", data),
                {
                    "kind": "unattended",
                    "resolved_by": "unattended",
                    "resolver_id": "ouro.unattended",
                    "reason": "No interactive user is available.",
                },
                batch_calls=batch_calls,
                batch_index=batch_index,
                review_cache=review_cache,
            )
            return
        question = result.status == "waiting_user" and not definition.resumable
        action = "answer" if question else "resume"
        self._record_return(attempt, running, running.wait(result.status, action, data))

    def _record_return(
        self,
        attempt: RunAttempt,
        running: ToolCallRecord,
        result: ToolOutcomeRecord | ToolCallRecord,
        *,
        tool_grant: SessionToolGrant | None = None,
    ) -> None:
        try:
            if isinstance(result, ToolOutcomeRecord):
                if result.session_observation is not None:
                    running = running.with_host(session_observation=result.session_observation)
                    result = replace(result, session_observation=None)
                self.persist(
                    attempt,
                    (replace(running, status="completed"),),
                    (result,),
                    tool_grant=tool_grant,
                )
            else:
                self.persist(attempt, (result,))
        except ToolResultContractError as exc:
            self.persist(attempt, (running.failure("invalid_result", str(exc), uncertain=True),))

    async def _enter(
        self,
        attempt: RunAttempt,
        live: ResolvedToolCall,
        running: ToolCallRecord,
        answer: JsonObject | None,
        *,
        prior: bool,
    ) -> ToolWait | ToolOutcomeRecord | None:
        try:
            facts = attempt.run.checkpoint
            # Program progress is committed with every step. An empty activation
            # list is authoritative, even after restoring a suspended call.
            source = facts.program if facts.program is not None else facts.submission
            activations = (source or {}).get("mode_activations", facts.mode_activations)
            if isinstance(activations, list):
                running = replace(
                    running, mode_activations=tuple(a for a in activations if isinstance(a, str))
                )
            result = await live.invoke(running, answer)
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
            elif result.control and not result.is_error:
                session = self.query.get_session(attempt.session_id)
                try:
                    changes = SessionMode.edits(
                        attempt.snapshot,
                        session,
                        str(result.control["owner_id"]),
                        result.control["edits"],
                    )
                    session.modes.apply(changes)
                except ConflictError as exc:
                    return running.outcome(
                        {"content": f"{running.tool_name} rejected: {exc}. Mode unchanged."},
                        is_error=True,
                    )
            return result
        except ToolNotDispatched as exc:
            failed = running.failure("not_dispatched", redact_text(str(exc)), uncertain=prior)
        except UnknownToolOutcome as exc:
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

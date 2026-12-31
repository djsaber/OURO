"""Capability hooks and session mode arbitration."""

import asyncio
from collections.abc import AsyncIterator, Callable
from copy import deepcopy

from ouro.kernel.errors import ConflictError
from ouro.kernel.ports.extensions import CapabilitySnapshot, HookPhase, HookPoint, HookRegistration
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort
from ouro.kernel.redaction import redact_text
from ouro.kernel.session import (
    ActiveMode,
    InputDisposition,
    ModeMutation,
    QueuedInput,
    SessionModeState,
    SessionSnapshot,
)
from ouro.kernel.values import Json, JsonObject, new_id


class HookRunner:
    async def decisions(
        self,
        snapshot: CapabilitySnapshot,
        point: HookPoint,
        session: SessionSnapshot,
        payload: JsonObject,
        *,
        phase: HookPhase | None = None,
        before_invoke: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[HookRegistration, JsonObject]]:
        active = frozenset(m.mode_id for m in session.modes.modes)
        hooks = snapshot.hooks_for(point, active_modes=active)
        for hook in sorted(hooks, key=lambda h: (h.priority, h.owner_id)):
            if (
                hook.point != point
                or (phase is not None and hook.phase != phase)
                or (hook.when_mode is not None and hook.when_mode not in active)
            ):
                continue
            if before_invoke is not None:
                before_invoke()
            try:
                async with asyncio.timeout(hook.timeout_seconds):
                    result = await hook.invoke(deepcopy(session), deepcopy(payload))
                if result is not None and not isinstance(result, dict):
                    raise TypeError("A hook decision must be an object or None")
            except Exception as exc:
                detail = redact_text(str(exc)) or type(exc).__name__
                reason = f"{point} hook from {hook.owner_id} failed: {detail}"
                if point in {"on_input", "before_tool_call"}:
                    yield hook, {"deny": reason}
                    return
                raise ConflictError(reason) from None
            if result is not None:
                yield hook, result


class SessionMode:
    @staticmethod
    def mutation(
        snapshot: CapabilitySnapshot,
        session: SessionSnapshot,
        owner: str,
        mode_id: str,
        state: JsonObject | None,
        *,
        rotate: bool = False,
        usage_binding: str | None = None,
        exclusive: bool = True,
        context_delivered: bool = False,
        retain_binding: bool = False,
    ) -> ModeMutation:
        spec = snapshot.get_mode(mode_id)
        if spec is None or spec.owner_id != owner:
            raise ConflictError("mode is not owned by the caller")
        active = next((m for m in session.modes.modes if m.mode_id == mode_id), None)
        if active and active.owner_id != owner:
            raise ConflictError("active mode has a different owner")
        new = (
            ActiveMode(
                mode_id,
                owner,
                active.activation_id if active and not rotate else new_id(),
                spec.exclusive_domain if exclusive else None,
                state,
                branch_policy=spec.branch_policy,
                projection_tags=spec.projection_tags,
                context_delivered=context_delivered,
                usage_binding=active.usage_binding if retain_binding and active else usage_binding,
            )
            if state is not None
            else None
        )
        return ModeMutation(
            mode_id,
            active.version if active else None,
            new,
            release_activation=active.activation_id if active and (not new or rotate) else None,
        )

    @classmethod
    def edits(
        cls, snapshot: CapabilitySnapshot, session: SessionSnapshot, owner: str, edits: Json
    ) -> tuple[ModeMutation, ...]:
        if not isinstance(edits, list):
            return ()
        changes = []
        for edit in edits:
            if not isinstance(edit, dict) or not isinstance(mode := edit.get("mode_id"), str):
                raise ValueError("invalid mode edit")
            state = edit.get("state")
            if state is not None and not isinstance(state, dict):
                raise ValueError("invalid mode state")
            binding = edit.get("usage_binding")
            if binding is not None and not isinstance(binding, str):
                raise ValueError("invalid usage binding")
            changes.append(
                cls.mutation(
                    snapshot,
                    session,
                    owner,
                    mode,
                    state,
                    rotate=edit.get("rotate") is True,
                    usage_binding=binding,
                    retain_binding="usage_binding" not in edit,
                    context_delivered=edit.get("context_delivered") is True,
                    exclusive=edit.get("exclusive") is not False,
                )
            )
        return tuple(changes)

    @classmethod
    def release_owner(
        cls,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        session: SessionSnapshot,
        owner: str,
    ) -> tuple[SessionModeState, str | None]:
        changes = tuple(
            ModeMutation(m.mode_id, m.version, None, release_activation=m.activation_id)
            for m in session.modes.modes
            if m.owner_id == owner
        )
        return cls.commit(
            ledger,
            query,
            session,
            changes,
            command_inputs=InputDisposition(owner, "cancelled"),
        )

    @staticmethod
    def commit(
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        session: SessionSnapshot,
        changes: tuple[ModeMutation, ...],
        inputs: tuple[QueuedInput, ...] = (),
        command_inputs: InputDisposition | None = None,
        request_abort: str | None = None,
    ) -> tuple[SessionModeState, str | None]:
        released = {change.release_activation for change in changes if change.release_activation}
        run_id = session.state.active_run_id
        abort_run = None
        if released and run_id and session.state.status == "suspended":
            batch = query.get_active_tool_batch(session.meta.session_id, run_id)
            if batch and any(
                c.status in {"waiting_user", "waiting_approval"}
                and (c.interaction or {}).get("owner_activation_id") in released
                for c in batch.calls
            ):
                abort_run = run_id
        modes = ledger.commit_mode_change(
            session.meta.session_id,
            changes,
            expected_epoch=session.state.history_epoch,
            inputs=inputs,
            abort_run=abort_run,
            command_inputs=command_inputs,
            request_abort=request_abort,
        )
        return modes, abort_run

"""Authorization of a single tool attempt, including edits and pending answers."""

from dataclasses import dataclass, replace
from typing import Self

from .permissions import PermissionMode
from .tool import ToolCallRecord, ToolDefinition, same_json
from .values import JsonObject


@dataclass(frozen=True, slots=True)
class AuthorizedCall:
    call: ToolCallRecord
    action: str
    answer: JsonObject | None


@dataclass(slots=True)
class CallAuthorization:
    """Review the proposed arguments in hook order before applying live permission."""

    call: ToolCallRecord
    answer: JsonObject | None
    action: str
    approved: bool
    requires_approval: bool = False

    @classmethod
    def begin(
        cls, call: ToolCallRecord, definition: ToolDefinition, answer: JsonObject | None
    ) -> Self | ToolCallRecord:
        binding = call.binding
        current = definition.binding
        if not call.host:
            # Legacy admissions stored the advertised effect and omitted resumability.
            current.pop("resumable", None)
            current["effect"] = definition.effect
        if binding is not None and binding != current:
            return call.failure("binding_changed", "pending tool binding changed")

        interaction = call.interaction or {}
        approved = interaction.get("approved") is True
        if not call.host or binding is None:
            call = replace(call, interaction=interaction | {"binding": definition.binding})
        if call.status == "waiting_approval":
            if answer is None or answer.get("approved") is not True:
                return call.failure(
                    "approval_declined", str((answer or {}).get("reason") or "approval declined")
                )
            approved = True
            edited = answer.get("arguments", call.arguments)
            if not isinstance(edited, dict):
                return call.failure("invalid_arguments", "invalid or locked tool arguments")
            if not same_json(edited, call.arguments):
                if call.started_at:
                    return call.failure("invalid_arguments", "invalid or locked tool arguments")
                call = call.edited(edited)
            pending = interaction.get("pending_answer")
            answer = pending if isinstance(pending, dict) else None

        action = call.host.get("action")
        if not isinstance(action, str):
            action = "execute"
            if call.started_at:
                question = call.status == "waiting_user" or (answer or {}).get("kind") == "answer"
                action = "answer" if question and not definition.resumable else "resume"
        return cls(call, answer, action, approved)

    def apply_hook(self, decision: JsonObject) -> ToolCallRecord | None:
        if decision.get("deny") or decision.get("permission") == "deny":
            return self.call.failure(
                "hook_denied", str(decision.get("deny") or "permission denied")
            )
        self.requires_approval |= decision.get("permission") == "approval"
        arguments = decision.get("arguments")
        if isinstance(arguments, dict) and not same_json(arguments, self.call.arguments):
            if self.call.started_at:
                return self.call.failure(
                    "locked_arguments", "a started call cannot change its arguments"
                )
            self.requires_approval |= self.approved
            self.approved = False
            self.call = self.call.edited(arguments)
        return None

    def decide(
        self, permission: PermissionMode, *, unattended: bool
    ) -> AuthorizedCall | ToolCallRecord:
        """Return a rejected or waiting record for persistence, or the authorized action."""
        if permission == "deny":
            return self.call.failure("permission_denied", "permission denied")
        interaction = (self.call.interaction or {}).copy()
        if (permission == "approval" or self.requires_approval) and not self.approved:
            if not unattended:
                return self.call.wait(
                    "waiting_approval", self.action, {"pending_answer": self.answer}
                )
            interaction["approval"] = {"resolved_by": "host_policy", "resolver_id": "ouro.afk"}
            interaction["approved"] = True
        elif self.approved:
            interaction["approved"] = True
        interaction.pop("pending_answer", None)
        call = replace(self.call, interaction=interaction)
        if call.wait_id:
            call = call.with_host(wait_id=None)
        if not call.host:
            call = call.with_host()
        return AuthorizedCall(call, self.action, self.answer)

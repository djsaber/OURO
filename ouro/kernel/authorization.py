"""Authorization of a single tool attempt, including edits, workspace binding, and review."""

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self

from .permissions import (
    AuthorizationGrant,
    AuthorizationRequirement,
    ReviewDecision,
    evaluate_grant,
    restrict_requirement,
    sanitize_review_reason,
)
from .session import SessionToolGrant
from .tool import (
    FileScope,
    ToolCallRecord,
    ToolDefinition,
    clone_json_object,
    decode_file_scope,
    encode_file_scope,
    same_json,
)
from .values import JsonObject

UNATTENDED_APPROVAL_DECLINED_PROMPT = (
    "Unattended mode is active and the user is unavailable to approve this tool call, so "
    "approval was automatically declined. Choose an alternative within your authorized scope, "
    "or finish independent work and report what requires user approval."
)


def resolve_base_directory(workspace: str | None) -> str:
    """Resolve the absolute base directory governing relative paths for a workspace."""
    try:
        base = Path.cwd() if workspace is None else Path(workspace).expanduser()
        return os.path.realpath(base, strict=os.path.ALLOW_MISSING)
    except OSError, RuntimeError, ValueError:
        return ""


def resolve_file_scope(scope: FileScope, base_dir: str) -> FileScope:
    """Bind raw declarations to host targets once per authorization check."""
    targets = None
    if base_dir:
        try:
            base = Path(base_dir)
            targets = tuple(
                os.path.realpath(base / Path(path).expanduser(), strict=os.path.ALLOW_MISSING)
                for path in scope.paths
            )
        except OSError, RuntimeError, ValueError:
            pass  # An unresolved scope can be escalated but cannot authorize dispatch.
    return replace(scope, base_dir=base_dir, resolved_paths=targets)


@dataclass(frozen=True, slots=True)
class AuthorizedCall:
    call: ToolCallRecord
    action: str
    answer: JsonObject | None


@dataclass(slots=True)
class CallAuthorization:
    """Track binding, workspace/scope consistency, phased hooks, and grants for one attempt."""

    call: ToolCallRecord
    answer: JsonObject | None
    action: str
    granted: AuthorizationGrant
    checked_workspace: str | None = None
    checked_base_dir: str = ""
    has_bound_file_scope: bool = False
    bound_file_scope: FileScope | None = None
    requires_human_approval: bool = False
    approval_exempt: bool = False
    reviewer_id: str | None = None
    reviewer_reason: str = ""
    requested_grant: SessionToolGrant | None = None

    @staticmethod
    def can_release(call: ToolCallRecord, grants: tuple[SessionToolGrant, ...]) -> bool:
        return (
            call.status == "waiting_approval"
            and call.host.get("session_eligible") is True
            and "approval_workspace" in call.host
            and "approval_file_scope" in call.host
            and any(
                grant.binding == call.authority.binding
                and grant.workspace == call.host.get("approval_workspace")
                and grant.base_dir == call.host.get("approval_base_dir")
                for grant in grants
            )
        )

    @classmethod
    def begin(
        cls,
        call: ToolCallRecord,
        definition: ToolDefinition,
        answer: JsonObject | None,
        *,
        workspace: str | None = None,
        base_dir: str | None = None,
        grants: tuple[SessionToolGrant, ...] = (),
    ) -> Self | ToolCallRecord:
        effective_base_dir = resolve_base_directory(workspace) if base_dir is None else base_dir
        authority = call.authority
        binding = authority.binding
        if binding is not None and binding != definition.binding:
            return call.failure("binding_changed", "pending tool binding changed")

        host = call.host
        has_bound_workspace = "approval_workspace" in host and isinstance(
            host.get("approval_base_dir"), str
        )
        if "approval_workspace" in host or "approval_base_dir" in host:
            if not has_bound_workspace:
                return call.failure("workspace_changed", "approval workspace binding is incomplete")
            if (
                host["approval_workspace"] != workspace
                or host["approval_base_dir"] != effective_base_dir
            ):
                return call.failure(
                    "workspace_changed", "session workspace changed before execution"
                )

        has_bound_file_scope = False
        bound_file_scope: FileScope | None = None
        if "approval_file_scope" in host:
            valid_scope, decoded_scope = decode_file_scope(host["approval_file_scope"])
            if not valid_scope:
                return call.failure("binding_changed", "approval file scope binding is invalid")
            has_bound_file_scope = True
            bound_file_scope = decoded_scope

        stored_grant = authority.granted
        granted: AuthorizationGrant = "none"
        reviewer_id: str | None = None
        reviewer_reason = ""
        if stored_grant in {"user", "reviewer"} and has_bound_workspace and has_bound_file_scope:
            if stored_grant == "user":
                granted = "user"
            else:
                granted = "reviewer"
                approval_meta = authority.approval
                if isinstance(approval_meta, dict):
                    if isinstance(resolver := approval_meta.get("resolver_id"), str):
                        reviewer_id = resolver
                    if isinstance(reason_val := approval_meta.get("reason"), str):
                        reviewer_reason = reason_val

        if binding is None:
            call = replace(call, authority=replace(authority, binding=definition.binding))
        requested_grant = None
        if call.status == "waiting_approval" and answer is None:
            # A sibling grant can be revoked after this wait was scheduled for recheck.
            if not cls.can_release(call, grants):
                return call
            answer = authority.pending_answer
        elif call.status == "waiting_approval" and answer is not None:
            if answer.get("approved") is not True:
                return call.failure(
                    "approval_declined", str(answer.get("reason") or "approval declined")
                )
            if not has_bound_workspace:
                return call.failure(
                    "workspace_changed", "pending approval is missing workspace binding"
                )
            granted = "user"
            raw_edited = answer.get("arguments", call.arguments)
            if not isinstance(raw_edited, dict):
                return call.failure("invalid_arguments", "invalid or locked tool arguments")
            try:
                edited = clone_json_object(raw_edited)
            except ValueError, RecursionError:
                return call.failure("invalid_arguments", "invalid or locked tool arguments")
            if not same_json(edited, call.arguments):
                if call.started_at:
                    return call.failure("invalid_arguments", "invalid or locked tool arguments")
                call = call.edited(edited)
                has_bound_file_scope = False
                bound_file_scope = None
            elif not has_bound_file_scope:
                return call.failure(
                    "binding_changed", "pending approval is missing file scope binding"
                )
            if answer.get("for_session") is True:
                if not effective_base_dir:
                    return call.failure("workspace_changed", "cannot verify session directory")
                requested_grant = SessionToolGrant(
                    definition.binding, workspace, effective_base_dir
                )
            answer = authority.pending_answer

        action = call.host.get("action")
        if not isinstance(action, str):
            action = "execute"
            if call.started_at:
                question = call.status == "waiting_user" or (answer or {}).get("kind") == "answer"
                action = "answer" if question and not definition.resumable else "resume"
        return cls(
            call=call,
            answer=answer,
            action=action,
            granted=granted,
            approval_exempt=definition.approval_exempt,
            checked_workspace=workspace,
            checked_base_dir=effective_base_dir,
            has_bound_file_scope=has_bound_file_scope,
            bound_file_scope=bound_file_scope,
            reviewer_id=reviewer_id,
            reviewer_reason=reviewer_reason,
            requested_grant=requested_grant,
        )

    def bind_file_scope(self, file_scope: FileScope | None) -> ToolCallRecord | None:
        if file_scope is not None:
            file_scope = resolve_file_scope(file_scope, self.checked_base_dir)
        if self.has_bound_file_scope and file_scope != self.bound_file_scope:
            return self.call.failure("binding_changed", "tool file scope changed")
        self.bound_file_scope = file_scope
        self.has_bound_file_scope = True
        return None

    def check_workspace(
        self,
        workspace: str | None,
        *,
        base_dir: str | None = None,
    ) -> ToolCallRecord | None:
        effective_base_dir = resolve_base_directory(workspace) if base_dir is None else base_dir
        if workspace != self.checked_workspace or effective_base_dir != self.checked_base_dir:
            return self.call.failure(
                "workspace_changed", "session workspace changed before execution"
            )
        return None

    def _apply_permission_decision(self, decision: JsonObject) -> ToolCallRecord | None:
        if "permission" in decision and decision["permission"] is not None:
            permission = decision["permission"]
            if not isinstance(permission, str) or permission not in ("ask", "deny"):
                return self.call.failure(
                    "invalid_hook_decision",
                    f"unsupported hook permission: {permission!r}",
                )
        deny = decision.get("deny")
        if deny or decision.get("permission") == "deny":
            message = deny if isinstance(deny, str) and deny else "permission denied"
            return self.call.failure("hook_denied", message)
        if decision.get("permission") == "ask":
            self.requires_human_approval = True
        return None

    def apply_transform_hook(self, decision: JsonObject) -> ToolCallRecord | None:
        if rejected := self._apply_permission_decision(decision):
            return rejected
        if "arguments" in decision and decision["arguments"] is not None:
            arguments = decision["arguments"]
            if not isinstance(arguments, dict):
                return self.call.failure(
                    "invalid_hook_decision", "hook arguments must be a JSON object"
                )
            try:
                cloned = clone_json_object(arguments)
            except (ValueError, RecursionError) as exc:
                return self.call.failure(
                    "invalid_hook_decision", f"hook arguments must be valid JSON: {exc}"
                )
            if not same_json(cloned, self.call.arguments):
                if self.call.started_at:
                    return self.call.failure(
                        "locked_arguments", "a started call cannot change its arguments"
                    )
                if self.granted == "user" or self.call.status == "waiting_approval":
                    self.requires_human_approval = True
                self.granted = "none"
                self.requested_grant = None
                self.has_bound_file_scope = False
                self.bound_file_scope = None
                self.reviewer_id = None
                self.reviewer_reason = ""
                if self.call.interaction and "review" in self.call.interaction:
                    self.call = replace(
                        self.call,
                        interaction={
                            k: v for k, v in self.call.interaction.items() if k != "review"
                        }
                        or None,
                    )
                self.call = self.call.edited(cloned)
        return None

    def apply_guard_hook(self, decision: JsonObject) -> ToolCallRecord | None:
        if "arguments" in decision and decision["arguments"] is not None:
            return self.call.failure(
                "invalid_hook_decision", "guard hook cannot modify tool arguments"
            )
        return self._apply_permission_decision(decision)

    def effective_requirement(
        self, requirement: AuthorizationRequirement
    ) -> AuthorizationRequirement:
        if self.approval_exempt and requirement != "deny":
            return "allow"
        if self.requires_human_approval:
            return restrict_requirement(requirement, "ask")
        return requirement

    def evaluate(
        self, requirement: AuthorizationRequirement, grants: tuple[SessionToolGrant, ...] = ()
    ) -> AuthorizationRequirement:
        # A standing permission satisfies policy only. Hooks and changed proposals
        # can still require a fresh, call-specific decision.
        if requirement in {"ask", "review"} and any(
            grant.binding == self.call.authority.binding
            and grant.workspace == self.checked_workspace
            and grant.base_dir == self.checked_base_dir
            for grant in grants
        ):
            requirement = "allow"
        return evaluate_grant(self.effective_requirement(requirement), self.granted)

    def apply_review(self, reviewer_id: str, decision: ReviewDecision) -> None:
        reason = sanitize_review_reason(decision.reason)
        self.reviewer_id = reviewer_id
        self.reviewer_reason = reason
        if decision.decision == "allow":
            self.granted = "reviewer"
            return
        interaction = (self.call.interaction or {}).copy()
        interaction["review"] = {"reviewer_id": reviewer_id, "reason": reason}
        self.call = replace(self.call, interaction=interaction)

    def _target_facts(self) -> JsonObject:
        return {
            "approval_workspace": self.checked_workspace,
            "approval_base_dir": self.checked_base_dir,
            "approval_file_scope": encode_file_scope(self.bound_file_scope),
        }

    def deny(self) -> ToolCallRecord:
        return self.call.failure("permission_denied", "permission denied")

    def settle_ask(self, *, unattended: bool) -> ToolCallRecord:
        if unattended:
            message = UNATTENDED_APPROVAL_DECLINED_PROMPT
            if self.granted == "none" and self.reviewer_reason:
                message = f"{message} Reviewer reason: {self.reviewer_reason}"
            authority = replace(
                self.call.authority,
                approval={"resolved_by": "unattended", "resolver_id": "ouro.unattended"},
                pending_answer=None,
            )
            return replace(self.call, authority=authority).failure(
                "approval_unattended_declined", message
            )
        call = self.call.with_host(
            **self._target_facts(), session_eligible=not self.requires_human_approval
        )
        call = replace(call, authority=replace(call.authority, pending_answer=self.answer))
        return call.wait("waiting_approval", self.action, call.interaction or {})

    def authorize(self) -> AuthorizedCall:
        approval = self.call.authority.approval
        if self.granted == "user":
            approval = {"resolved_by": "user"}
        elif self.granted == "reviewer" and (self.reviewer_id is not None or approval is None):
            approval = {"resolved_by": "reviewer", "resolver_id": self.reviewer_id or ""}
            if self.reviewer_reason:
                approval["reason"] = self.reviewer_reason
        authority = replace(
            self.call.authority, granted=self.granted, approval=approval, pending_answer=None
        )
        call = replace(self.call, authority=authority).with_host(
            **self._target_facts(), wait_id=None
        )
        return AuthorizedCall(call, self.action, self.answer)

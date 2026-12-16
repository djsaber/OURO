from __future__ import annotations

import pytest

from ouro.kernel.authorization import CallAuthorization
from ouro.kernel.permissions import PermissionMode, resolve_tool_permission
from ouro.kernel.session import ApprovalMode
from ouro.kernel.tool import ToolCallRecord, ToolDefinition


def test_hook_rewrite_after_approval_requires_a_new_decision():
    definition = ToolDefinition("Save", "Save settings")
    call = ToolCallRecord("batch", "call", 0, "Save", {"value": 0})
    waiting = call.wait("waiting_approval", "execute", {})
    review = CallAuthorization.begin(
        waiting, definition, {"approved": True, "arguments": {"value": 1}}
    )
    assert isinstance(review, CallAuthorization)
    assert review.apply_hook({"arguments": {"value": True}}) is None
    pending = review.decide("auto", unattended=False)
    assert pending.status == "waiting_approval" and pending.wait_id != waiting.wait_id
    assert pending.arguments["value"] is True
    assert pending.host["original_arguments"] == {"value": 0}


def test_unattended_approval_cannot_override_a_live_denial():
    call = ToolCallRecord("batch", "call", 0, "Save")
    review = CallAuthorization.begin(call, ToolDefinition("Save", "Save settings"), None)
    assert isinstance(review, CallAuthorization)
    assert review.apply_hook({"permission": "approval"}) is None
    rejected = review.decide("deny", unattended=True)
    assert rejected.status == "failed" and rejected.host["error_code"] == "permission_denied"


@pytest.mark.parametrize(
    ("approval_mode", "tool_permission", "expected"),
    [
        ("inherit", "auto", "auto"),
        ("inherit", "approval", "approval"),
        ("inherit", "deny", "deny"),
        ("auto", "auto", "auto"),
        ("auto", "approval", "auto"),
        ("auto", "deny", "deny"),
        ("approval", "auto", "approval"),
        ("approval", "approval", "approval"),
        ("approval", "deny", "deny"),
        ("deny", "auto", "deny"),
        ("deny", "approval", "deny"),
        ("deny", "deny", "deny"),
    ],
)
def test_approval_mode_resolves_every_tool_permission(
    approval_mode: ApprovalMode,
    tool_permission: PermissionMode,
    expected: str,
) -> None:
    assert resolve_tool_permission(tool_permission, approval_mode) == expected


@pytest.mark.parametrize("approval_mode", ["inherit", "auto", "approval", "deny"])
@pytest.mark.parametrize(
    ("permission_mode", "override", "expected"),
    [
        ("auto", "deny", "auto"),
        ("deny", "auto", "deny"),
    ],
)
def test_tool_controlled_permission_ignores_host_strategy_and_override(
    approval_mode: ApprovalMode,
    permission_mode: PermissionMode,
    override: PermissionMode,
    expected: str,
) -> None:
    assert (
        resolve_tool_permission(
            permission_mode,
            approval_mode,
            permission_control="tool",
            override=override,
        )
        == expected
    )

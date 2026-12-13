from __future__ import annotations

import pytest

from ouro.kernel.permissions import PermissionMode, resolve_tool_permission
from ouro.kernel.session import ApprovalMode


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

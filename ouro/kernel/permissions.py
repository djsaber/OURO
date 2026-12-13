from typing import Literal, assert_never, cast, get_args

from .session import ApprovalMode

ToolPolicyMode = Literal["approval", "deny"]

PermissionMode = Literal["auto", "approval", "deny"]
ToolPermissionControl = Literal["host", "tool"]

SESSION_APPROVAL_MODES = cast(
    tuple[ApprovalMode, ...],
    get_args(ApprovalMode.__value__),
)

_PERMISSION_RANK: dict[PermissionMode, int] = {
    "auto": 0,
    "approval": 1,
    "deny": 2,
}


def restrict_tool_permission(
    permission_mode: PermissionMode,
    constraint: PermissionMode,
) -> PermissionMode:
    """Return the stricter of two permission decisions."""

    if _PERMISSION_RANK[constraint] > _PERMISSION_RANK[permission_mode]:
        return constraint
    return permission_mode


def resolve_tool_permission(
    permission_mode: PermissionMode,
    approval_mode: ApprovalMode,
    *,
    permission_control: ToolPermissionControl = "host",
    override: PermissionMode | None = None,
) -> PermissionMode:
    """Resolve permission according to the authority declared by the tool definition."""

    match permission_control:
        case "tool":
            return permission_mode
        case "host":
            configured_mode = override or permission_mode
        case _ as invalid_control:
            assert_never(invalid_control)

    if configured_mode == "deny":
        return "deny"

    match approval_mode:
        case "inherit":
            return configured_mode
        case "auto":
            return "auto"
        case "approval":
            return "approval"
        case "deny":
            return "deny"
        case _ as invalid_mode:
            assert_never(invalid_mode)

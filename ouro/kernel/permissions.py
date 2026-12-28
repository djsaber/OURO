from dataclasses import dataclass, field
from typing import Literal, cast, get_args

from .redaction import redact_text
from .session import ApprovalMode, SessionKind
from .tool import FileScope, ToolEffect
from .values import JsonObject

type ToolPolicyOverride = Literal["allow", "ask", "deny"]
type AuthorizationRequirement = Literal["allow", "review", "ask", "deny"]
type AuthorizationGrant = Literal["none", "reviewer", "user"]

SESSION_APPROVAL_MODES = cast(
    tuple[ApprovalMode, ...],
    get_args(ApprovalMode.__value__),
)
TOOL_POLICY_OVERRIDES = cast(
    tuple[ToolPolicyOverride, ...],
    get_args(ToolPolicyOverride.__value__),
)

MAX_REVIEW_REASON_LENGTH = 512

_REQUIREMENT_RANK: dict[AuthorizationRequirement, int] = {
    "allow": 0,
    "review": 1,
    "ask": 2,
    "deny": 3,
}


def restrict_requirement(
    requirement: AuthorizationRequirement,
    constraint: AuthorizationRequirement,
) -> AuthorizationRequirement:
    """Return the stricter of two authorization requirements."""

    if _REQUIREMENT_RANK[constraint] > _REQUIREMENT_RANK[requirement]:
        return constraint
    return requirement


def resolve_policy_override(
    tool_override: ToolPolicyOverride | None,
    group_override: ToolPolicyOverride | None = None,
) -> ToolPolicyOverride | None:
    """Combine a single-tool override with its at-most-one owning group override."""

    if tool_override == "deny" or group_override == "deny":
        return "deny"
    return tool_override if tool_override is not None else group_override


def resolve_tool_requirement(
    effect: ToolEffect,
    approval_mode: ApprovalMode,
    *,
    tool_override: ToolPolicyOverride | None = None,
    group_override: ToolPolicyOverride | None = None,
) -> AuthorizationRequirement:
    """Resolve the pre-dispatch authorization requirement for a tool call."""

    override = resolve_policy_override(tool_override, group_override)
    if override == "deny":
        return "deny"
    if override == "ask":
        return "allow" if approval_mode == "full_auto" else "ask"
    if override == "allow":
        return "allow"
    if effect in {"control", "read_only"} or approval_mode == "full_auto":
        return "allow"
    if approval_mode == "review":
        return "review"
    return "ask"


def evaluate_grant(
    requirement: AuthorizationRequirement,
    granted: AuthorizationGrant,
) -> AuthorizationRequirement:
    """Single pure transition shared by initial evaluation and pre-dispatch verification."""

    if requirement == "deny":
        return "deny"
    if requirement == "ask":
        return "allow" if granted == "user" else "ask"
    if requirement == "review":
        return "allow" if granted in {"reviewer", "user"} else "review"
    return "allow"


def sanitize_review_reason(reason: str) -> str:
    """Redact credentials, normalize whitespace, and bound reviewer explanations."""

    return " ".join(redact_text(reason).split())[:MAX_REVIEW_REASON_LENGTH]


@dataclass(frozen=True, slots=True)
class ReviewCall:
    tool_call_id: str
    tool_name: str
    identity: str
    source: str
    effect: ToolEffect
    batch_index: int
    file_scope: FileScope | None = None
    arguments: JsonObject = field(default_factory=dict)
    metadata: JsonObject = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ReviewInput:
    source: Literal["user", "task", "delegation", "plugin", "host"]
    text: str


@dataclass(frozen=True, slots=True)
class ReviewStep:
    tool_name: str
    effect: ToolEffect
    is_error: bool
    summary: str


@dataclass(frozen=True, slots=True)
class ReviewContext:
    call: ReviewCall
    session_id: str
    session_kind: SessionKind
    workspace: str | None
    approval_mode: ApprovalMode
    unattended: bool
    active_modes: tuple[str, ...]
    batch: tuple[ReviewCall, ...] = ()
    batch_truncated: bool = False
    recent_inputs: tuple[ReviewInput, ...] = ()
    recent_steps: tuple[ReviewStep, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    decision: Literal["allow", "ask"]
    reason: str = ""

    def __post_init__(self) -> None:
        if self.decision not in {"allow", "ask"}:
            raise ValueError("review decision must be 'allow' or 'ask'")
        if not isinstance(self.reason, str):
            raise ValueError("review reason must be a string")

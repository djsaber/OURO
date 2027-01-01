from __future__ import annotations

import pytest

from ouro.kernel.authorization import AuthorizedCall, CallAuthorization
from ouro.kernel.delegation import DelegatedAuthority, SpawnPolicy
from ouro.kernel.permissions import (
    AuthorizationGrant,
    AuthorizationRequirement,
    ReviewDecision,
    ToolPolicyOverride,
    evaluate_grant,
    resolve_policy_override,
    resolve_tool_requirement,
    restrict_requirement,
)
from ouro.kernel.ports.extensions import HookRegistration
from ouro.kernel.program import ProgramError, ProgramProgress
from ouro.kernel.session import ApprovalMode, SessionToolGrant
from ouro.kernel.tool import (
    FileScope,
    ToolAuthority,
    ToolCallRecord,
    ToolDefinition,
    ToolEffect,
    ToolOutcomeRecord,
)


def test_mcp_cannot_declare_control_effect() -> None:
    with pytest.raises(ValueError, match="MCP.*control"):
        ToolDefinition("Remote", "Remote tool", source="mcp", effect="control")


@pytest.mark.parametrize("effect", ["control", "read_only", "state_changing", "unknown"])
@pytest.mark.parametrize("approval_mode", ["ask", "review", "full_auto"])
@pytest.mark.parametrize("tool_override", [None, "allow", "ask", "deny"])
@pytest.mark.parametrize("group_override", [None, "allow", "ask", "deny"])
def test_resolve_tool_requirement_all_192_combinations(
    effect: ToolEffect,
    approval_mode: ApprovalMode,
    tool_override: ToolPolicyOverride | None,
    group_override: ToolPolicyOverride | None,
) -> None:
    actual = resolve_tool_requirement(
        effect,
        approval_mode,
        tool_override=tool_override,
        group_override=group_override,
    )
    if tool_override == "deny" or group_override == "deny":
        expected = "deny"
    else:
        effective = tool_override if tool_override is not None else group_override
        if effective == "ask":
            expected = "allow" if approval_mode == "full_auto" else "ask"
        elif effective == "allow":
            expected = "allow"
        elif effect in {"control", "read_only"} or approval_mode == "full_auto":
            expected = "allow"
        elif approval_mode == "review":
            expected = "review"
        else:
            expected = "ask"
    assert actual == expected


@pytest.mark.parametrize(
    ("requirement", "granted", "expected"),
    [
        ("allow", "none", "allow"),
        ("allow", "reviewer", "allow"),
        ("allow", "user", "allow"),
        ("review", "none", "review"),
        ("review", "reviewer", "allow"),
        ("review", "user", "allow"),
        ("ask", "none", "ask"),
        ("ask", "reviewer", "ask"),
        ("ask", "user", "allow"),
        ("deny", "none", "deny"),
        ("deny", "reviewer", "deny"),
        ("deny", "user", "deny"),
    ],
)
def test_evaluate_grant_all_12_cells(
    requirement: AuthorizationRequirement,
    granted: AuthorizationGrant,
    expected: AuthorizationRequirement,
) -> None:
    assert evaluate_grant(requirement, granted) == expected


def test_resolve_policy_override_deny_always_wins() -> None:
    assert resolve_policy_override("allow", "deny") == "deny"
    assert resolve_policy_override("deny", "allow") == "deny"
    assert resolve_policy_override("ask", "deny") == "deny"
    assert resolve_policy_override("allow", "ask") == "allow"
    assert resolve_policy_override(None, "ask") == "ask"
    assert resolve_policy_override(None, None) is None


def test_restrict_requirement_is_monotone() -> None:
    assert restrict_requirement("allow", "review") == "review"
    assert restrict_requirement("review", "ask") == "ask"
    assert restrict_requirement("ask", "deny") == "deny"
    assert restrict_requirement("ask", "review") == "ask"
    assert restrict_requirement("deny", "allow") == "deny"


@pytest.mark.parametrize("live_requirement", ["allow", "review", "ask"])
@pytest.mark.parametrize("unattended", [False, True])
def test_post_approval_transform_rewrite_requires_fresh_human_confirmation(
    live_requirement: AuthorizationRequirement,
    unattended: bool,
) -> None:
    definition = ToolDefinition("Save", "Save settings", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Save", {"value": 0})
    initial = CallAuthorization.begin(call, definition, None, workspace="/ws", base_dir="/ws")
    assert isinstance(initial, CallAuthorization)
    initial.bind_file_scope(None)
    waiting = initial.settle_ask(unattended=False)
    auth = CallAuthorization.begin(
        waiting,
        definition,
        {"approved": True, "arguments": {"value": 1}},
        workspace="/ws",
        base_dir="/ws",
    )
    assert isinstance(auth, CallAuthorization)
    assert auth.granted == "user"
    assert auth.apply_transform_hook({"arguments": {"value": True}}) is None
    assert auth.granted == "none"
    assert auth.requires_human_approval is True
    assert auth.evaluate(live_requirement) == "ask"
    settled = auth.settle_ask(unattended=unattended)
    if unattended:
        assert settled.status == "failed"
        assert settled.host["error_code"] == "approval_unattended_declined"
    else:
        assert settled.status == "waiting_approval"
        assert settled.wait_id != waiting.wait_id
        assert settled.arguments["value"] is True
        assert settled.host["original_arguments"] == {"value": 0}
        assert settled.host["approval_workspace"] == "/ws"
        assert settled.host["approval_base_dir"] == "/ws"


def test_post_approval_transform_rewrite_clears_stale_review_metadata() -> None:
    definition = ToolDefinition("Save", "Save settings", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Save", {"value": 0})
    auth = CallAuthorization.begin(call, definition, None, workspace="/ws", base_dir="/ws")
    assert isinstance(auth, CallAuthorization)
    auth.bind_file_scope(None)
    auth.apply_review("builtin.rules", ReviewDecision("ask", "old reason"))
    waiting = auth.settle_ask(unattended=False)
    assert isinstance(waiting, ToolCallRecord)
    assert waiting.interaction == {
        "review": {"reviewer_id": "builtin.rules", "reason": "old reason"}
    }

    resumed = CallAuthorization.begin(
        waiting, definition, {"approved": True}, workspace="/ws", base_dir="/ws"
    )
    assert isinstance(resumed, CallAuthorization)
    assert resumed.apply_transform_hook({"arguments": {"value": 2}}) is None
    rewait = resumed.settle_ask(unattended=False)
    assert isinstance(rewait, ToolCallRecord)
    assert rewait.interaction is None


def test_user_edited_approval_remains_valid_without_transform_rewrite() -> None:
    definition = ToolDefinition("Save", "Save settings", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Save", {"value": 0})
    auth = CallAuthorization.begin(call, definition, None, workspace="/ws", base_dir="/ws")
    assert isinstance(auth, CallAuthorization)
    auth.bind_file_scope(None)
    waiting = auth.settle_ask(unattended=False)
    assert isinstance(waiting, ToolCallRecord)

    resumed = CallAuthorization.begin(
        waiting,
        definition,
        {"approved": True, "arguments": {"value": 1}},
        workspace="/ws",
        base_dir="/ws",
    )
    assert isinstance(resumed, CallAuthorization)
    assert resumed.has_bound_file_scope is False
    assert resumed.evaluate("ask") == "allow"
    authorized = resumed.authorize()
    assert isinstance(authorized, AuthorizedCall)
    assert authorized.call.arguments == {"value": 1}
    assert authorized.call.interaction is None
    assert authorized.call.authority.granted == "user"


def test_workspace_change_before_resume_or_dispatch_fails_closed() -> None:
    definition = ToolDefinition("Write", "Write file", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Write", {"path": "note.txt"})
    auth = CallAuthorization.begin(call, definition, None, workspace="/ws-a", base_dir="/ws-a")
    assert isinstance(auth, CallAuthorization)
    auth.bind_file_scope(FileScope(False, ("note.txt",)))
    waiting = auth.settle_ask(unattended=False)
    assert isinstance(waiting, ToolCallRecord)
    assert waiting.host["approval_workspace"] == "/ws-a"
    assert waiting.host["approval_base_dir"] == "/ws-a"

    drifted = CallAuthorization.begin(
        waiting, definition, {"approved": True}, workspace="/ws-b", base_dir="/ws-b"
    )
    assert isinstance(drifted, ToolCallRecord)
    assert drifted.status == "failed"
    assert drifted.host["error_code"] == "workspace_changed"
    assert drifted.started_at is None

    same = CallAuthorization.begin(
        waiting, definition, {"approved": True}, workspace="/ws-a", base_dir="/ws-a"
    )
    assert isinstance(same, CallAuthorization)
    assert same.bound_file_scope == auth.bound_file_scope
    assert same.bound_file_scope.resolved_paths
    dispatch_drift = same.check_workspace("/ws-b", base_dir="/ws-b")
    assert dispatch_drift is not None
    assert dispatch_drift.host["error_code"] == "workspace_changed"
    assert dispatch_drift.started_at is None


def test_null_and_relative_workspaces_record_and_verify_base_dir() -> None:
    definition = ToolDefinition("Write", "Write file", effect="state_changing")
    for ws_value in (None, "."):
        call = ToolCallRecord("batch", "call", 0, "Write", {"path": "note.txt"})
        auth = CallAuthorization.begin(
            call, definition, None, workspace=ws_value, base_dir="/cwd-a"
        )
        assert isinstance(auth, CallAuthorization)
        auth.bind_file_scope(FileScope(False, ("note.txt",)))
        waiting = auth.settle_ask(unattended=False)
        assert isinstance(waiting, ToolCallRecord)
        assert "approval_workspace" in waiting.host
        assert waiting.host["approval_workspace"] == ws_value
        assert waiting.host["approval_base_dir"] == "/cwd-a"

        cwd_drift = CallAuthorization.begin(
            waiting, definition, {"approved": True}, workspace=ws_value, base_dir="/cwd-b"
        )
        assert isinstance(cwd_drift, ToolCallRecord)
        assert cwd_drift.host["error_code"] == "workspace_changed"

        ws_drift = CallAuthorization.begin(
            waiting, definition, {"approved": True}, workspace="/cwd-a", base_dir="/cwd-a"
        )
        assert isinstance(ws_drift, ToolCallRecord)
        assert ws_drift.host["error_code"] == "workspace_changed"


def test_missing_target_evidence_cannot_reuse_stored_grant_or_approval() -> None:
    definition = ToolDefinition("Write", "Write file", effect="state_changing")
    # Stored reviewer grant without target evidence resets to none.
    stale_wait = ToolCallRecord(
        "batch",
        "call",
        0,
        "Write",
        {"path": "a.txt"},
        status="waiting_user",
        authority=ToolAuthority(binding=definition.binding, granted="reviewer"),
    ).start()
    resumed = CallAuthorization.begin(
        stale_wait, definition, {"kind": "answer", "value": "ok"}, workspace="/ws", base_dir="/ws"
    )
    assert isinstance(resumed, CallAuthorization)
    assert resumed.granted == "none"

    # Waiting approval missing approval_file_scope fails closed.
    incomplete_approval = (
        ToolCallRecord("batch", "call", 0, "Write", {"path": "a.txt"})
        .with_host(approval_workspace="/ws", approval_base_dir="/ws")
        .wait("waiting_approval", "execute", {})
    )
    rejected = CallAuthorization.begin(
        incomplete_approval, definition, {"approved": True}, workspace="/ws", base_dir="/ws"
    )
    assert isinstance(rejected, ToolCallRecord)
    assert rejected.status == "failed"
    assert rejected.host["error_code"] == "binding_changed"


def test_transform_hook_isolates_arguments_and_rejects_unhashable_permission() -> None:
    definition = ToolDefinition("Save", "Save settings", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Save", {"value": "initial"})
    auth = CallAuthorization.begin(call, definition, None, workspace="/ws", base_dir="/ws")
    assert isinstance(auth, CallAuthorization)

    shared = {"value": "expected", "nested": ["a"]}
    assert auth.apply_transform_hook({"arguments": shared}) is None
    shared["value"] = "unexpected"
    shared["nested"].append("b")
    assert auth.call.arguments == {"value": "expected", "nested": ["a"]}

    bad_perm = auth.apply_guard_hook({"permission": ["ask"]})
    assert bad_perm is not None
    assert bad_perm.host["error_code"] == "invalid_hook_decision"

    bad_json = auth.apply_transform_hook({"arguments": {"bad": {1, 2}}})
    assert bad_json is not None
    assert bad_json.host["error_code"] == "invalid_hook_decision"


def test_guard_hook_rejects_argument_edits_and_invalid_permissions() -> None:
    definition = ToolDefinition("Save", "Save settings", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Save", {"value": 1})

    auth = CallAuthorization.begin(call, definition, None, workspace="/ws")
    assert isinstance(auth, CallAuthorization)
    rejected = auth.apply_guard_hook({"arguments": {"value": 1}})
    assert rejected is not None
    assert rejected.host["error_code"] == "invalid_hook_decision"

    for bad_perm in ("allow", "review", "unknown", 123):
        auth = CallAuthorization.begin(call, definition, None, workspace="/ws")
        assert isinstance(auth, CallAuthorization)
        rejected = auth.apply_guard_hook({"permission": bad_perm})
        assert rejected is not None
        assert rejected.host["error_code"] == "invalid_hook_decision"

    auth = CallAuthorization.begin(call, definition, None, workspace="/ws")
    assert isinstance(auth, CallAuthorization)
    assert auth.apply_guard_hook({"permission": "ask"}) is None
    assert auth.requires_human_approval is True
    assert auth.evaluate("allow") == "ask"


def test_hook_registration_rejects_transform_phase_outside_before_tool_call() -> None:
    async def noop(session, payload):
        return None

    HookRegistration("before_tool_call", "test", noop, phase="transform")
    HookRegistration("before_tool_call", "test", noop, phase="guard")
    HookRegistration("after_tool_call", "test", noop, phase="guard")
    with pytest.raises(ValueError, match="before_tool_call"):
        HookRegistration("after_tool_call", "test", noop, phase="transform")


def test_unattended_auto_declines_with_sanitized_reviewer_reason_and_preserves_in_ptc() -> None:
    definition = ToolDefinition("Bash", "Run command", effect="state_changing")
    call = ToolCallRecord("batch", "call", 0, "Bash", {"command": "echo hi"})
    auth = CallAuthorization.begin(call, definition, None, workspace="/ws")
    assert isinstance(auth, CallAuthorization)
    auth.apply_review(
        "builtin.rules",
        ReviewDecision("ask", "Shell call needs confirmation (token=secret123)"),
    )
    declined = auth.settle_ask(unattended=True)
    assert isinstance(declined, ToolCallRecord)
    assert declined.status == "failed"
    assert declined.host["error_code"] == "approval_unattended_declined"
    assert "secret123" not in str(declined.host["diagnostic"])
    assert "token=***" in str(declined.host["diagnostic"])
    assert declined.authority.approval is not None
    assert declined.authority.approval == {
        "resolved_by": "unattended",
        "resolver_id": "ouro.unattended",
    }

    parent = ToolCallRecord(
        "pbatch",
        "pcall",
        0,
        "RunCode",
        {"code": "pass"},
        authority=ToolAuthority(
            binding={"identity": "RunCode", "effect": "control", "source": "builtin"}
        ),
    ).with_host(program_parent=True)
    progress = ProgramProgress(parent, {"Bash": definition.binding}, ())
    step_call = declined.with_host(step=1, parent_call_id="pcall", exclusive=False)
    with pytest.raises(ProgramError) as exc_info:
        progress.settle(
            step_call, ToolOutcomeRecord(*step_call.key, {}, True), (), interrupted=False
        )
    assert exc_info.value.code == "approval_unattended_declined"
    assert "Shell call needs confirmation" in str(exc_info.value)
    assert "secret123" not in str(exc_info.value)


def test_unattended_approval_cannot_override_a_live_denial() -> None:
    call = ToolCallRecord("batch", "call", 0, "Save")
    auth = CallAuthorization.begin(call, ToolDefinition("Save", "Save settings"), None)
    assert isinstance(auth, CallAuthorization)
    assert auth.apply_guard_hook({"permission": "ask"}) is None
    assert auth.evaluate("deny") == "deny"
    rejected = auth.deny()
    assert isinstance(rejected, ToolCallRecord)
    assert rejected.status == "failed"
    assert rejected.host["error_code"] == "permission_denied"


def test_crash_recovery_preserves_unknown_outcome_for_control_state_changing_and_unknown() -> None:
    for effect in ("control", "state_changing", "unknown"):
        definition = ToolDefinition("Tool", "Tool", effect=effect)
        call = ToolCallRecord(
            "batch", "call", 0, "Tool", authority=ToolAuthority(binding=definition.binding)
        ).with_host()
        started = call.start()
        failed = started.failure("interrupted", "boom", uncertain=True)
        assert failed.status == "unknown_outcome"

    ro_def = ToolDefinition("Read", "Read", effect="read_only")
    ro_call = ToolCallRecord(
        "batch", "call", 0, "Read", authority=ToolAuthority(binding=ro_def.binding)
    ).with_host()
    assert ro_call.start().failure("interrupted", "boom", uncertain=True).status == "failed"


def test_spawn_policy_allows_control_and_read_only_when_allow_write_false() -> None:
    policy = SpawnPolicy(allow_write=False)
    assert policy.allows_tool(ToolDefinition("Read", "Read", effect="read_only")) is True
    assert policy.allows_tool(ToolDefinition("AskUser", "Ask", effect="control")) is True
    assert policy.allows_tool(ToolDefinition("Write", "Write", effect="state_changing")) is False
    assert policy.allows_tool(ToolDefinition("Custom", "Custom", effect="unknown")) is False


def test_delegated_authority_checks_four_level_requirement() -> None:
    tool = ToolDefinition(
        "Write", "Write", effect="state_changing", identity="ouro.host/tools/Write"
    )
    authority = DelegatedAuthority(
        approval_mode="review",
        unattended=True,
        effective_tools=(DelegatedAuthority.tool_identity(tool) | {"requirement": "review"},),
    )
    assert authority.requirement(tool) == "review"
    other = ToolDefinition("Edit", "Edit", effect="state_changing", identity="ouro.host/tools/Edit")
    assert authority.requirement(other) == "deny"


def test_session_consent_matches_registration_and_base_but_never_overrides_guards():
    definition = ToolDefinition("Send", "Send", identity="notes:Send", source="user_plugin")
    call = ToolCallRecord("batch", "call", 0, "Send", {})
    auth = CallAuthorization.begin(call, definition, None, base_dir="/a")
    assert isinstance(auth, CallAuthorization)
    grant = SessionToolGrant(definition.binding, None, "/a")
    assert auth.evaluate("ask", (grant,)) == "allow"
    assert auth.evaluate("review", (grant,)) == "allow"
    assert auth.evaluate("deny", (grant,)) == "deny"
    other = SessionToolGrant({**definition.binding, "identity": "other:Send"}, None, "/a")
    assert auth.evaluate("ask", (other,)) == "ask"
    assert auth.evaluate("ask", (SessionToolGrant(definition.binding, None, "/b"),)) == "ask"
    auth.apply_guard_hook({"permission": "ask"})
    assert auth.evaluate("allow", (grant,)) == "ask"
    assert auth.evaluate("ask", (grant,)) == "ask"
    assert auth.apply_guard_hook({"permission": "deny"}).host["error_code"] == "hook_denied"

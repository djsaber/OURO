# Tool approval architecture review and refactoring plan

The original review on 2026-12-24 used `ef6c29f` as its baseline. The refactor now uses SQLite schema 14 and session archive version 9. This record describes the implemented decisions and the regression checks that protect them.

For the high-level principles, trade-offs, and conceptual model governing this refactor, see [Tool approval and unattended control](../design/tool-approval.md).

## Scope and baseline

| Dimension | Baseline at `ef6c29f` |
|---|---|
| Session approval modes | `Literal["inherit", "approval", "auto", "deny"]` in `ouro/kernel/session.py` |
| Presence / interaction axis | `interaction_mode: Literal["interactive", "unattended"]` in `ouro/kernel/session.py` |
| Tool effect vocabulary | `Literal["read_only", "state_changing", "unknown"]` in `ouro/kernel/tool.py` |
| Per-tool permission fields | `ToolDefinition.permission_mode` + `ToolDefinition.permission_control` (`"host" \| "tool"`) |
| Home permission config | `PermissionConfig(tools, plugins)` keyed by display name, mapping to `"auto" \| "approval" \| "deny"` |
| MCP permission config | `MCPServerConfig.permission_mode` + `tool_effect_overrides` (remote `readOnlyHint` always downgraded to `"unknown"`) |
| Task target policy | `AgentTaskTarget.approval_mode: Literal["afk", "inherit", "auto", "approval", "deny"]` |
| Database / archive format | SQLite `user_version = 10`, session archive manifest `version = 5` |

The baseline mixed tool declarations with user policy. Changing modes could discard overrides, and unattended execution could grant an approval. The refactor separates those decisions, binds grants to the exact target and shares the same authorization path across native calls and program steps.

### Out of scope

- **Rich TUI approval UX**: Inline diff previews for `Edit`/`Write`, multiline command rendering with `cwd`, subagent argument previews, inline "deny with feedback" composer input, and "allow for session" quick actions are intentionally deferred to a separate TUI interaction pass. TUI changes here are strictly limited to synchronizing mode presets, the unattended switch, settings forms, and keybinding safety with the refactored framework contract.
- **OS-level process sandboxing, universal file access control, and workspace file checkpoints**: Kernel/OS isolation (Seatbelt, bubblewrap, Windows Restricted Token), cross-mode sensitive-read blocking, and turn-level workspace rollback are separate initiatives orthogonal to the approval framework.

## Decisions and tradeoffs

[Tools](../../ouro/kernel/tool.py) declare capabilities. Users set policy. Reviewers decide whether a call can skip human confirmation. The host checks that the invocation still matches its authorization.

- **Approval mode** defaults to `ask`. The alternatives are `review` and `full_auto`. Plan and Goal add workflow constraints independently.
- **Unattended** defaults to off. Enabling it leaves the approval mode and existing waits unchanged. New requests for human approval are declined with `approval_unattended_declined`. `AskUser` returns guidance, supported resumable tools receive `kind="unattended"` and other questions fail with `UserInputUnavailable`.
- **AFK** sets both fields together. `--afk`, `ouro session afk <id> on` and `/approval auto/away` set `full_auto` with unattended operation. `ouro session afk <id> off` selects interactive `ask`.
- **Session ownership** applies to every run origin, including scheduled inputs, plugin continuations, child deliveries, recovery and import. [Tasks](../specs/automation.md#scheduled-tasks) default to `review` with unattended operation and initialize only new sessions. Reuse requires a matching absolute workspace. A workspace change starts a fresh session. Subagent profiles inherit each field once at creation or pin independent values.
- **Tool effects** are `control`, `read_only`, `state_changing` and `unknown`. Built-ins and trusted local plugins can declare `control`. The host rejects it for MCP tools. User MCP effect overrides are local trust decisions.
- **Programmatic calls** use `RunCode` as the carrier controlled by `tool_execution.ptc.enabled`. Each inner call has its own policy and grants.

### Canonical policy identities

| Source | Single-tool policy | Owning group |
|---|---|---|
| Built-in | `permissions.tools["ouro.host/tools/<name>"]` | None |
| Local plugin | `permissions.tools["<owner_id>:<tool_name>"]` | `permissions.plugins[owner_id]` |
| Plugin-bundled MCP | `permissions.tools["<owner_id>:<exposed_tool_name>"]` | `permissions.plugins[owner_id]` |
| User-configured MCP | `tool_policy_overrides[remote_name]` in `mcp.json` | Server `policy` in `mcp.json` |

The CLI expands a bare built-in name before saving. The configuration reader rejects bare keys, `RunCode` and user MCP addresses in `permissions.tools`. For bundled MCP, `notes-demo__Save` is the exposed name and `notes:notes-demo__Save` is its policy identity. Both SDK construction and host connection reject `policy`, `tool_policy_overrides`, `trust_annotations` and `tool_effect_overrides` in the bundled configuration.

An applicable `deny` wins. Otherwise the single-tool override takes precedence over its owning group. [Permission resolution](../../ouro/kernel/permissions.py) orders requirements as `allow < review < ask < deny`. A reviewer grant satisfies `review`, a human grant also satisfies `ask` and neither overrides `deny`.

## Authorization invariants

- **Call binding, workspace binding, and replay integrity**: Approval binds to `(session_id, run_id, history_epoch, batch_id, tool_call_id, attempt, wait_id)`, exact `definition.binding`, exact JSON arguments (`same_json`), `approval_workspace`, the resolved base directory and the declared and resolved file targets. Any drift fails with `binding_changed` or `workspace_changed` without recording a new `started_at`. Arguments lock once `started_at` is persisted; `pending_answer`, `action == "answer"`, and `mode_activations` replay semantics remain intact.
- **Two-phase tool durability and crash recovery**: `started_at` stays persisted before handler entry and `tool_outcomes` after return. `ToolCallRecord.failure` continues treating only `effect == "read_only"` as safely repeatable; interrupted `control`, `state_changing`, and `unknown` calls still classify as `unknown_outcome` when uncertain.
- **Hook priority and fail-closed safety**: Hooks run in `(priority, owner_id)` order within their phase, failing closed to `deny` on timeout, exception, invalid decision shape, unknown `permission` value, or illegal argument rewrite in a `guard` hook.
- **Unattended switch non-retroactivity**: Toggling `unattended` or `approval_mode` never resolves previously suspended `waiting_approval` or `waiting_user` calls; it governs subsequent decisions only.
- **Programmatic Tool Calling (`RunCode`) parity and diagnostic fidelity**: Inner `call()` steps traverse the identical authorization pipeline, and `ProgramProgress.settle` preserves sanitized bounded diagnostics for `approval_declined` and `approval_unattended_declined` (including any reviewer explanation).
- **Independent, creation-fixed subagent authority**: `AgentProfile` supports optional `approval_mode` and `unattended` (`None` inherits the parent session once at creation; explicit values fix the child session). `DelegatedAuthority` resolves both values uniformly across sync, async, model, and host spawns, writes them to the child `SessionMeta` (immutable thereafter in `SessionLedger.update_metadata`), and freezes per-tool `AuthorizationRequirement` ceilings derived from the child's resolved settings while still enforcing `SpawnPolicy`, `tool_selection`, and explicit `deny`. `SpawnPolicy.allows_tool` permits `effect in {"read_only", "control"}` when `allow_write=False` (still excluding `AGENT_CONTROL_TOOL_NAMES` from child grants) so read-only subagents retain `AskUser` and `TodoList`. `SendAgentMessage` validates ownership, handle validity, child availability, and sender-side tool policy without comparing parent and child modes.
- **Workflow plugin independence**: Native approval works identically with all optional built-in plugins (`plan`, `goal`, `agent_context`) disabled. When `plan` is enabled, its `before_tool_call` guard continues confining edits to the designated plan file and explicitly blocking `SpawnAgent` while Plan mode is active.

## Implemented architecture

### Approval requirements

The kernel tests cover all 192 combinations of effect, session mode and the two optional overrides.

| Effective `override` | `effect` | `ask` | `review` | `full_auto` |
|---|---|---|---|---|
| `deny` (at tool OR group) | any | `deny` | `deny` | `deny` |
| `ask` | any (incl. `control`, `read_only`) | `ask` | `ask` | `allow` |
| `allow` | any | `allow` | `allow` | `allow` |
| `None` | `control` | `allow` | `allow` | `allow` |
| `None` | `read_only` | `allow` | `allow` | `allow` |
| `None` | `state_changing` / `unknown` | `ask` | `review` | `allow` |

### Built-in, plugin, and MCP capability classification

| Tools | `effect` | Optional `describe_file_scope` | Notes |
|---|---|---|---|
| `AskUser`, `TodoList` | `control` | `None` | Allowed by default, retained by read-only subagents (`SpawnPolicy`) |
| `EnterPlanMode`, `ExitPlanMode` | `control` | `None` | Allowed by default, `ExitPlanMode` runs its own resumable review dialog |
| `CreateGoal`, `UpdateGoal`, `GetGoal` | `control` | `None` | Allowed by default, subject to explicit `deny` / `ask` overrides |
| `SpawnAgent`, `SendAgentMessage`, `InterruptAgent` | `control` | `None` | Excluded from child grants; explicitly blocked in Plan mode's guard hook |
| `Read`, `Glob`, `Grep`, `ViewImage` | `read_only` | `None` | Allowed automatically unless narrowed by `ask` / `deny` override or hook |
| `Write` | `state_changing` | `FileScope(mode in {"create", "append"}, (path,))` | Exclusive create and append are eligible for rules review. Overwrite escalates. |
| `Edit` | `state_changing` | `FileScope(False, (path,))` | Escalates under `builtin.rules` |
| Shell tools | `state_changing` | `None` | Escalate under `builtin.rules` |
| Local `sdk.Tool` | Defaults to `unknown` | Optional | Declared scope must cover the entire external effect |
| User MCP tool | `unknown`, `state_changing` or locally trusted `read_only` | `None` | A local effect override takes priority over annotation trust |
| Bundled MCP tool | `unknown` or `state_changing` | `None` | Remote read-only claims remain untrusted |

### Execution and review

[ToolBatchExecutor](../../ouro/app/execution/tools.py) and [CallAuthorization](../../ouro/kernel/authorization.py) share one decision loop for ordinary calls, resumes and direct answer delivery.

1. Validate binding and workspace, apply transform hooks and validate the resulting arguments. A transform after user approval that changes arguments revokes the grant and requires fresh human confirmation, even in `full_auto`. A user's own edit during approval rebinds the scope.
2. [ToolRuntimePort.authorize](../../ouro/kernel/ports/tools.py) returns the live requirement, file scope and bound handler. The host resolves declared paths once per check and shares the result with guard hooks and reviewers. The host rechecks after hooks, including hooks that return no decision.
3. Evaluate the current requirement against the earned grant. A review runs outside execution slots. Recheck the target and policy after the reviewer returns. Only a still-required review can escalate its `ask` verdict. A denial takes priority, and a relaxed policy can make the verdict unnecessary.
4. Settle a new confirmation request using current presence. Deliver ordinary answers directly after authorization. An uninterrupted new call reuses its resolution. A resumed call or one that waited for capacity rechecks before dispatch. If another review is required, it runs outside the slot. Record the start before entering the handler and release the slot before processing an interaction.

[Built-in rules](../../ouro/app/execution/reviewers.py) require a state-changing call with complete additive scope in the workspace. The host expands `~` and resolves links while allowing missing targets. The rules escalate resolution errors, symlink loops, external targets and [sensitive paths](../specs/tools-and-interactions.md), including `.git` and credential files. They skip file-content reads, existence prechecks, history queries and large argument copies. Atomic exclusive creation protects existing bytes. An append can still change how a file behaves.

[Plugin reviewers](../../ouro/sdk/plugins/__init__.py) register through `EngineExtensions.approval_reviewers`. A reviewer returns `allow` or `ask`. The host supplies the registered ID and redacts and limits the reason to 512 characters. A missing reviewer, invalid decision, timeout or error escalates. For `needs_context=True`, a current call above 32 KiB including its header, scope, arguments and metadata escalates before reviewer invocation. Batch context is limited to 64 KiB, recent inputs to 4 KiB and recent steps to 12 entries and 8 KiB.

### Configuration and persistence

A `config/config.json` file can combine tool and plugin defaults with reviewer settings.

```json
{
  "permissions": {
    "tools": {
      "ouro.host/tools/Edit": "allow",
      "notes:AppendNote": "allow",
      "notes:notes-demo__Save": "deny"
    },
    "plugins": {
      "notes": "allow"
    },
    "reviewer_id": "builtin.rules",
    "reviewer_timeout_seconds": 10.0
  }
}
```

[RuntimeSettingsResolver.update_permissions](../../ouro/config/runtime.py) preserves non-default reviewer settings when clearing the last override. [MCP configuration](../specs/extensions.md#configuration) uses `config/mcp.json`. Single-tool patches preserve unrelated entries. Supplying the full override map replaces it.

[SQLite schema 14](../../ouro/adapters/sqlite/schema.sql) stores `approval_mode` and `unattended` on the session. [Archive version 9](../specs/data-transfer.md) keeps those settings and removes `granted` and `approval` from ready and waiting calls on import. The destination host checks its current policy.

[CLI and terminal hosts](../specs/cli-and-hosts.md#command-scope) share the same modes. Top-level flags supply terminal defaults without changing a resumed session. `run --session` saves explicit overrides before submitting input. The terminal groups both settings under `/approval`. Tab toggles unattended operation in that menu. `Alt+A` cycles `ask` and `review`.

## Evaluation and risks

### Acceptance test matrix

| Scenario | Required outcome |
|---|---|
| Tool `allow` combined with owning plugin or MCP server `deny` | Blocked (`deny` at any applicable level wins) |
| Plugin-bundled `sdk.MCP` tool (`<owner>:<exposed_name>`) with single-tool override, plugin `deny`, or self-declared `policy="allow"` | Single-tool override persists across restarts; plugin `deny` always wins; plugin self-declared policy/trust fields are rejected |
| `control` tool with explicit user `ask` override | Prompts in `ask` / `review`; allowed in `full_auto` |
| `transform` hook rewrites args after user approval when live mode is `full_auto`, `review`, `ask`, or `unattended=True` | Prior approval revoked and fresh human confirmation required (or unattended decline), never auto-executed or delegated to Reviewer |
| `guard` hook inspects post-transform validated args; `guard` returning `arguments` or `phase="transform"` on non-`before_tool_call` | `guard` sees exact final args; illegal mutation or invalid hook phase fails closed |
| Legacy plugin hook returns `{"permission": "approval"}` or unknown permission value | Fails closed (`invalid_hook_decision`), never silently allowed |
| All 12 `(requirement, granted)` cells + session tightening `full_auto → review` while waiting for `_slots` | The newly required review runs once; no cell re-enters review after `granted="reviewer"` |
| Human approves a call and live requirement remains `ask` | `granted="user"` satisfies `ask`; executes cleanly without prompting twice |
| Workspace switches `A → B` before user answer, during post-resume hook wait, during async review, or while waiting for `_slots` | Stale authorization fails with `workspace_changed`; file is never written to `B` and no new `started_at` is recorded |
| Declared scope, resolved file target or tool binding changes before dispatch | Stale review invalidated (`binding_changed`); tool does not execute |
| `Write(mode="create")` approved by `builtin.rules`, then another process creates the file before dispatch | Atomic `open(..., "x")` fails cleanly with `FileExistsError`; existing file is not truncated |
| `Edit(path="notes.txt", old="alpha", new="")` or `Write(mode="overwrite")` in `review` mode | `FileScope(additive=False)` → `builtin.rules` conservatively returns `ask` |
| Unannotated third-party plugin (`file_scope=None`) or remote MCP tool in `review` mode | `builtin.rules` returns `ask` |
| Current call payload exceeds `32 KiB` under a `needs_context=True` reviewer that always returns `allow` | Host directly escalates to `ask` without invoking the reviewer |
| `unattended=True` and the current policy still requires review after escalation, timeout or failure | Auto-declines (`approval_unattended_declined`) and includes sanitized bounded reviewer reason in both native receipt and PTC parent diagnostic |
| Ordinary `action == "answer"` delivery for `AskUser` and `pending_answer` preservation | Recheck all requirements including `review`, preserve the answer across approval and deliver it without invoking the handler again |
| Reused task session widened (`ask + unattended` → `full_auto + interactive`) or tightened (`full_auto` → `ask + unattended`) by user | Subsequent scheduled dispatches, generic plugin continuations, and async child deliveries follow the session's current settings; editing task defaults only affects newly created sessions; changing workspace allocates a fresh session |
| Suspended task session exported and imported into another home (no `tasks` row) | Existing wait still requires a valid reply, grants on ready and waiting calls are stripped on import, and subsequent calls follow the session's saved settings without depending on a `tasks` table or run-level fallback |
| Subagent creation-time inherit vs fixed config (`sync`/`async`/host), parent/profile edits, `SendAgentMessage`, and metadata immutability | Inherit copies parent settings once at creation; fixed uses profile values (not capped by parent mode or forced unattended on host spawns); existing child keeps its creation values across parent/profile edits, retries, restarts, and `follow_up`/`steer`; direct `update_metadata` on child `approval_mode`/`unattended` raises `ConflictError`; `SpawnPolicy` and explicit `deny` remain enforced |
| Legacy bare-name `{"permissions": {"tools": {"Write": "deny"}}}` loaded at startup | Rejected with actionable `ConfigError` (never silently fails open) |
| Clearing the last tool/plugin override in `RuntimeSettingsResolver` | Retains configured `reviewer_id` and `reviewer_timeout_seconds` |
| Multi-MB `Write` payload reviewed by `builtin.rules` (`needs_context=False`) | Zero history reads and zero large-argument copies (`arguments={}` in `ReviewContext`) |
| Uninstalling plugin A (`Save` = `allow`) and installing plugin B (`Save`) | Plugin B's `Save` has a distinct registration identity and does not inherit `allow` |
| Read-only subagent (`SpawnPolicy.allow_write=False`) | Retains `AskUser` and `TodoList` (`control`), excludes `state_changing`/`unknown` |
| Slow async reviewer in Session A (`max_concurrency=1`) while Session B calls `Read` | Session B executes `Read` immediately without waiting for Session A's reviewer |
| Example plugins covered by `tests/plugins/test_plugin_examples.py` | Register against the updated SDK |
| Plan mode writes outside the workspace in `review` mode or tries to spawn a child | The built-in reviewer escalates a write to the designated plan file. The Plan guard blocks `SpawnAgent`. |
| Optional workflow plugins disabled | Native approval works independently. |
| Unattended operation enabled during a pending approval | The original wait ID remains valid. The next new request for approval is declined. |
| Uninterrupted read with no hooks | One authorization lookup before dispatch |
| Offline plugin or user MCP tool under a group `deny` | Saved tool override remains visible. A weaker choice cannot bypass the denial. |

### Verification

Use the full suite with branch coverage (minimum 80%), formatting, lint, Windows type, compilation and wheel checks in [CONTRIBUTING.md](../../CONTRIBUTING.md). The core regression suites cover [policy resolution](../../tests/kernel/test_approval_modes.py), [execution](../../tests/app/test_approval_architecture.py), [boundary cases](../../tests/app/test_approval_boundaries.py) and [live changes during review](../../tests/app/test_live_approval.py).

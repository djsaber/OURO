# Tool approval and unattended control

A personal agent gains new capabilities over time as the user installs plugins and connects Model Context Protocol (MCP) servers. Because the tool inventory is open and dynamic, approval cannot be wired to a fixed list of built-in tools. OURO governs every tool through one uniform authorization model built on a clear four-way split of responsibilities: **tools declare capabilities, users set policy, reviewers judge whether a call can skip confirmation, and the host guarantees that execution matches authorization**.

## Treat every tool through one uniform contract

Hardcoding approval rules around specific built-in tools—such as treating file edits one way and shell commands another inside the framework core—breaks down as soon as a user adds a note-taking plugin, a calendar connector, or a database server. Every special case fragments user expectations and forces core changes whenever new tools appear.

OURO treats built-in tools, plugin tools, and MCP tools through the same framework contract. The framework never branches on tool names to decide whether a call may run. Instead, every tool participates in authorization through two strictly separated concepts:

- **Capability effect (objective fact):** declared by the tool adapter or trusted capability source—whether invoking the tool controls session workflow, reads external state, changes external state, or has an unknown effect. Crash recovery, read-only delegation, and approval all rely on this fact, so users do not spoof a known mutating tool as read-only simply to skip prompts.
- **User policy (subjective preference):** owned exclusively by the user—whether the active approval mode governs the tool, or whether an explicit policy allows, requires confirmation for, or blocks it.

Separating objective capability from subjective policy prevents two common failure modes: tool authors granting themselves automatic execution on state-changing actions, and users having to stay in an awkward "inherit" mode just to keep their tool preferences active.

## Distinguish workflow controls from external actions

Not every tool acts on the user's files, processes, or external services. Some tools exist purely to coordinate the conversation itself—asking the user a clarifying question, updating a progress list, entering or exiting a planning workflow, tracking a session goal, or delegating work within the host's bounds.

Asking the user to approve a tool call before displaying the question that tool exists to ask creates redundant prompts. Conversely, letting a tool exempt itself from host governance undermines user sovereignty because the user could no longer disable it.

OURO classifies tool effects into four uniform categories while keeping final authority with the host and user:

| Effect | Scope | Default execution approval |
|---|---|---|
| `control` | Harness and session workflow controls, including interactive prompts and mode transitions | Bypassed by default; still subject to explicit user denial or confirmation overrides |
| `read_only` | Reads external information without mutating state | Allowed automatically across all approval modes unless narrowed by policy |
| `state_changing` | Mutates files, processes, configuration, or external services | Governed by the active approval mode and policy overrides |
| `unknown` | Undeclared or unverified external effect | Treated conservatively as `state_changing` |

Only built-in tools and locally enabled trusted plugins may declare `control`. Remote MCP servers can never claim `control`, preventing an external service from bypassing execution approval by labeling itself a workflow control.

The host reserves `ListSessions` and `ReadSession` for [local conversation access](side-conversations.md). Both use the home as their trust boundary and bypass approval policy, confirmation and review. A tool cannot opt into this behavior by declaring a read-only effect. Workflow guards can still reject a call.

## Trust remote metadata explicitly, never by default

Protocols such as MCP can advertise whether a remote tool is read-only or destructive. Ignoring those declarations completely forces the user to classify dozens of read-only tools manually, pushing users toward disabling safeguards altogether. Trusting them blindly allows a faulty or malicious remote server to execute state changes without review simply by advertising itself as read-only.

OURO splits discovery from trust. Built-in tools and locally enabled plugins declare their own effects directly. For an MCP server, OURO reads remote annotations for discovery, but defaults to treating remote read-only claims as `unknown` until the user explicitly enables server-level annotation trust or records a local classification override for that remote tool. That local classification is a trust assertion about an unverified external tool, not a mechanism for mislabeling known local mutators. Similarly, MCP servers bundled by a local plugin cannot self-grant user policy overrides or annotation trust; they remain bound by user policy, including any denial placed on the owning plugin.

## Keep approval modes minimal and independent of workflows

Approval modes express the user's tolerance for interruption versus autonomous action. Offering too many overlapping modes increases cognitive load, while tying approval modes to specific tools or conversational workflows confuses unrelated concerns. Optional workflows such as Plan or Goal add their own domain constraints through general extension points; they are not framework approval modes, and native approval must stand complete even when all workflow plugins are disabled.

OURO defines exactly three approval modes governing `state_changing` and `unknown` tools, forming a strict monotonic progression from confirmation to autonomy:

- **Ask (`ask`):** Read-only actions proceed automatically; state-changing and unknown actions require explicit approval. This is the predictable baseline for interactive sessions.
- **Reviewed auto (`review`):** Read-only actions proceed automatically; state-changing and unknown actions are evaluated by a pluggable approval reviewer, escalating to the user whenever risk is detected or positive safety evidence is missing.
- **Full auto (`full_auto`):** All tools proceed automatically except those explicitly denied by policy or blocked by active workflow hooks. This serves trusted tasks and isolated environments where interruption is undesirable.

## Apply user policy overrides consistently across modes

Because approval modes do not hardcode specific tools, users need a lightweight way to express durable exceptions: permanently blocking a dangerous tool from an MCP server, allowing a trusted note-taking or editing tool to run without prompts in `ask` mode, or requiring human confirmation on a sensitive action such as sending email even in `review` mode.

Most tools require no policy setting and simply follow the active approval mode. When a user configures an exception, it binds to the tool's stable registration identity (so replacing one plugin with another of the same display name never silently inherits prior trust) and uses one of three explicit overrides—`allow`, `ask`, or `deny`—under simple, conflict-free precedence:

1. **`deny` at any applicable level always wins.** If the tool itself or its owning group (plugin or MCP server) is set to `deny`, the call is blocked across all modes—including `full_auto`, unattended execution, and `control` tools.
2. **Soft overrides (`allow`, `ask`) resolve from specific to general:** tool override takes precedence over owning group override, which takes precedence over the session approval mode.
3. **Mode boundaries stay predictable:** `allow` skips review and prompts across `ask` and `review` modes globally (without imposing workspace or path restrictions, while still obeying active workflow hooks and delegation ceilings). `ask` requests human confirmation in `ask` and `review` modes, including on `read_only` and `control` tools. `full_auto` skips this request.

## Let the user choose the scope of consent

Every approval presents the tool and its final arguments through the same read-only JSON view. The user can approve this call, deny it with optional feedback, or allow the registered tool for the rest of the session. A denial gives the agent a reason to adjust its next step and leaves sibling calls independent.

A session grant satisfies a request for confirmation, including an explicit `ask`, and skips reviewer evaluation for that tool. It leaves global policy untouched. The engine still checks denials, workflow constraints and execution targets on every call. A guard can require a fresh decision even in a session with a grant.

The engine owns these grants across windows and restarts. Each grant belongs to a single primary session, tool binding and workspace. Users can inspect and revoke it in `/approval`. Forks, side conversations, imported sessions and subagents start without these grants. Subagent approvals are always per call.

A session grant can release matching calls already waiting in the same batch. If the grant is revoked before execution or a guard still requires confirmation, the original wait and its ID remain valid. Switching to unattended operation does not decline these existing waits.

## Separate approval policy from unattended execution

Whether a tool requires approval and whether a person is present to respond are orthogonal choices. A tool approval prompt, a clarifying question, and a plan confirmation dialog are all interactive actions produced during execution.

OURO models presence with an explicit **unattended** switch (`on` or `off`), independent of the three approval modes:

- When **unattended is off**, any interactive action pauses execution and waits for the user.
- When **unattended is on**, the host resolves interactive actions immediately without blocking and reports the exact reason to the model:
  - **AskUser** tells the model to decide independently within its authorized scope. Tools that require input and have no unattended handling return `UserInputUnavailable`.
  - **Resumable interactive workflows** with documented unattended policies apply those policies explicitly.
  - **New requests for tool approval** are automatically declined, carrying any sanitized review explanation back to the model.

Turning on **Unattended** leaves the approval mode unchanged. In `ask`, read-only and control tools can still run by default, as can tools explicitly allowed by policy. In `review`, a reviewer can also authorize eligible calls. New requests for human approval are declined. Earlier approvals and questions remain pending.

**AFK** applies a pair of settings. `--afk`, `ouro session afk <id> on` and `/approval auto/away` select `full_auto` with unattended operation enabled. `ouro session afk <id> off` selects interactive `ask`.

## Keep session as the single runtime owner

Every authorization and interaction check reads the current session's `approval_mode` and `unattended`, regardless of how the run started—user input, scheduled task, plugin continuation, asynchronous child result delivery, recovery, or archive import. Maintaining one authoritative owner eliminates competing run-level policy overlays and ensures that when a user adjusts a main session's approval or unattended mode, every subsequent check honors the updated settings immediately (without retroactively resolving existing waits).

- **Side conversations own their policies independently:** Unlike immutable subagents, a side conversation is a full primary session that manages its own live `approval_mode` and `unattended` settings independently of the main conversation. Adjusting settings in one never alters the other.
- **Scheduled tasks initialize new sessions:** New scheduled tasks default to `review` with unattended mode rather than silently granting `full_auto` to every tool installed in the future. A task applies its configured `approval_mode` and `unattended` only when creating a new session; reusing an existing session follows that session's current settings, while changing a reused task's workspace starts a fresh session rather than carrying prior directory context into a new directory.
- **Subagent sessions resolve once and stay immutable:** Each subagent runs in its own session. A subagent definition may either inherit the parent session's `approval_mode` and `unattended` (the default) or specify fixed values. Inheritance occurs once at creation time across synchronous, asynchronous, model, and host spawns, and the child's tool authorization requirements are derived from the child's resolved settings while still enforcing `SpawnPolicy`, tool selection, and explicit user `deny` overrides. Once created, a subagent session's `approval_mode` and `unattended` cannot be changed and are unaffected by later parent or profile edits. Parent and child sessions follow their own policies independently; `SendAgentMessage` does not compare or alter either side's permissions, retaining only delegation ownership, availability, and sender-side tool authorization checks.

## Delegate risk judgment to a pluggable approval reviewer

Static tool effects alone cannot separate a scoped workspace file creation from a destructive overwrite, an out-of-workspace write, or an off-intent command—especially for general-purpose tools such as shell runners, SQL executors, or HTTP clients. Rather than bloating static effect taxonomies or embedding tool-specific heuristics in the kernel, OURO isolates risk judgment behind a pluggable **Approval Reviewer** boundary invoked only in `review` mode:

- **Advisory gate, never a hard veto:** A reviewer answers one question—whether a call may safely skip human confirmation (`allow` or `ask`). It never issues permanent hard denials; hard prohibitions remain solely with user `deny` policies, workflow guards, and delegation ceilings. This keeps the three modes strictly ordered (`ask` ≤ `review` ≤ `full_auto`) while still letting unattended mode decline any escalated `ask` automatically with the reviewer's explanation.
- **Positive-evidence default:** The built-in deterministic rule reviewer approves a call only when a trusted local tool supplies complete, verifiable positive evidence of a bounded workspace file creation (exclusive creation so an existing file cannot be truncated) or file append targeting non-sensitive paths inside the session workspace. Edits, overwrites, deletion, unknown effects, missing scope, external targets and [sensitive paths](../specs/tools-and-interactions.md) escalate to `ask`. The reviewer never hardcodes workflow-plugin exemptions (such as special-casing Plan files). Users who want hands-free edits without a semantic reviewer can configure a global `allow` override for their editing tool (understanding that tool-level `allow` is not restricted to a single repository) or enable a semantic reviewer.
- **Semantic upgrade path:** Plugins or a future model-based reviewer can replace the default adapter over the exact same boundary, receiving bounded, isolated call details, clearly attributed user inputs, and bounded recent execution steps—keeping untrusted external tool output separate from user intent. Oversized payloads that cannot be inspected in full are escalated to `ask` directly by the host rather than judged from partial data.
- **Fail-safe degradation:** Any missing, failing, timed-out, or invalid reviewer verdict falls back to `ask`—never silently to `allow`—and exposes only fixed failure categories to the model with sanitized error details in local logs.

## Guarantee authorization integrity in one unified pipeline

All three approval modes—across native calls, programmatic tool calling steps (where `RunCode` is strictly the PTC execution carrier controlled by `tool_execution.ptc.enabled` rather than a per-tool policy target, and every inner `call()` goes through the full pipeline independently), and delegated child sessions—flow through one shared authorization pipeline rather than mode-specific routing branches. One shared pipeline guarantees that security invariants cannot drift across modes or break across mid-session mode switches and crash recovery:

- **Consistent final parameters and fresh human re-approval:** Parameter transformations finish and pass schema validation before constraint guards and authorization inspect the call. Accepted argument edits are isolated into host-owned JSON copies before validation and guard hooks inspect them. If a transformation alters arguments after a user has already approved them, the prior approval is revoked and fresh human confirmation is required even if the session mode has since relaxed.
- **Required versus granted authorization:** One pure check compares what level of authorization the live policy requires against what level this exact call has already earned (none, reviewer-approved, or user-approved). Tightening policy before dispatch triggers the missing review or confirmation instead of assuming a prior check occurred, while already-earned grants are never re-asked unnecessarily.
- **Full target binding through dispatch.** The host resolves declared paths against the session base directory and supplies the same target information to guards and the reviewer. It records the tool binding, final arguments, workspace, base directory, declared scope (including its absence) and resolved targets. After a wait, the host verifies that these facts still match. A changed home directory or redirected link can invalidate a grant even when the argument text is unchanged.

## Limits and trade-offs

- **No OS sandbox by default:** Approval governs which calls OURO authorizes, not what an authorized subprocess can access on the host. When a user selects `full_auto` or approves an arbitrary shell command, host filesystem and network permissions still apply. Even workspace-scoped path checks cannot prevent host-level symlink races or a workspace that itself contains OURO's home directory.
- **Read-only fast path does not inspect paths:** `read_only` tools bypass the approval reviewer to keep investigation responsive. Reading sensitive local files while processing untrusted external content therefore remains a confidentiality risk unless the user applies an explicit `ask` or `deny` policy override to sensitive read tools or uses an external sandbox.
- **Deterministic rule review trades convenience for predictability:** Without a semantic reviewer enabled, only workspace-bounded exclusive creation and append proceed automatically; editing or overwriting existing files, general-purpose open-world tools (such as shell execution), and dynamic tools without complete file scope escalate to `ask`. `additive=True` proves only that a tool creates or appends bytes by contract—appending to an existing configuration file or script can still break structured syntax (such as JSON) or alter subsequent behavior, so `review` mode is a deliberate risk-reduction boundary rather than a proof of harmlessness.
- **Semantic reviewers are probabilistic:** A future model-based reviewer trades latency and token cost for broad coverage across dynamic plugins and MCP servers, and can still misclassify edge cases; `deny` blocks calls in all modes and a reviewer cannot satisfy an explicit `ask`.

# Scheduled tasks, goals and delegation

OURO can start work on a schedule, continue a session toward a goal or hand a bounded task to a child. The same permission checks apply in each case. Unattended operation determines how the engine handles a request that would normally require a person.

## Unattended execution

Each session owns its approval mode (`ask`, `review` or `full_auto`) and the independent `unattended` flag. A main session uses its current settings for subsequent authorization and interaction checks, including queued work, plugin continuations, asynchronous child deliveries and recovery. Changing either setting leaves existing approval requests and questions pending.

**Unattended** changes how new requests for a person are handled. **AFK** is a preset that changes both settings together. AFK on sets `full_auto` and enables unattended operation. AFK off sets `ask` and disables unattended operation, regardless of the previous mode. The terminal status line shows the actual settings, for example `review/away`.

| Command | Effect |
|---|---|
| `ouro --afk` | Set new terminal session defaults to `full_auto` and unattended. Saved sessions and remembered drafts keep their settings. |
| `ouro --approval-mode review --unattended` | Set new terminal session defaults to `review` and unattended. |
| `ouro run --afk "List the project files"` | Save `full_auto` + `unattended=on` on the new or `--session` target, then submit the request. |
| `ouro run --approval-mode ask --unattended "Summarize the repo"` | Use `ask` and decline new requests for human approval. Read-only, control and explicitly allowed tools can still run. |
| `ouro session unattended <session_id> on\|off` | Toggle unattended mode independently of `approval_mode`. |
| `ouro session afk <session_id> on\|off` | Apply the AFK preset for the selected state. |
| `/approval [ask\|review\|auto]` | Select an approval mode without changing `unattended`. The terminal uses `auto` for `full_auto`. |
| `/approval away [on\|off]` or Tab in the approval menu | Toggle unattended operation without changing the approval mode. |
| `/approval auto/away` | Set `full_auto` and enable unattended operation together. |

- A denial, invalid argument, or workflow guard still blocks the call.
- With `unattended=true`, the host automatically declines each new request for human approval, including a review escalation or failure that still requires confirmation under the current policy. Native receipts and PTC parent diagnostics include a bounded diagnostic with any applicable sanitized reviewer explanation.
- Only the built-in `AskUser` returns unattended decision guidance. Its tool result tells the agent that unattended mode is active and asks it to decide from context within the authorized scope. The call completes immediately without recording a human answer.
- A resumable tool that declares `supports_unattended` receives a resolution with `kind=unattended`. The engine rechecks authorization outside tool concurrency slots before resuming. For example, `ExitPlanMode` applies its own plan confirmation policy.
- Other tools that require user input return `UserInputUnavailable`. The same applies if a tool asks again on resume.

An `ask_user_requested` event with `will_suspend=false` indicates that the run will proceed without waiting for a person. Child waits, budget limits, cancellation, and service failures still apply. Check the workspace, writable paths, credentials, and enabled plugins before enabling `full_auto` or AFK.

## Scheduled tasks

A task is an editable schedule. An execution is a single claimed occurrence. The local engine checks for due work while it runs. An operating system timer does not launch OURO on its behalf.

### Schedule

`TaskRecord` stores the task ID, revision, enabled state, next run time, and active execution ID. Updates check the revision. Each occurrence can be claimed once. A `TaskExecution` captures the schedule revision, planned time, target settings, session, and run. Edits leave accepted work intact.

`starts_at` and optional `ends_at` carry time zones. The end cannot precede the start. The `at` field specifies local hours and minutes in `timezone`.

- Frequencies are `hourly`, `daily`, `weekdays`, `weekly`, `monthly`, and `custom`. A custom interval is an integer from 1 to 10,000 minutes, hours, days, weeks, or months.
- Minutes and hours measure elapsed time. Calendar schedules use local time. Weekdays run from Monday (0) to Sunday (6).
- Skip nonexistent local times and months without the requested day. A repeated local time runs only on its first occurrence.

### Dispatch

The engine requires a nonblank workspace string and stores its resolved absolute path when saving a task. Relative paths use the engine's working directory at configuration time. Each claim retains the exact stored target. Changing the process directory or home later leaves that target intact.

With `session_mode=new`, each occurrence gets a new session. With `reuse`, the last session must have the same absolute workspace. A busy matching session delays dispatch. A different or unverified session workspace requires a fresh session. The old session keeps its history and settings.

An enabled schedule with an unresolved legacy workspace pauses until the user edits the directory and resumes it. On startup the engine checks outstanding claims before resuming child results or queued work. If the original target lacks a stable directory or the associated session has moved, the engine cancels the pending input or interrupts the unfinished run and records the reason. Editing the schedule for future occurrences leaves a valid outstanding claim intact.

The target specifies the instruction, workspace, model, reasoning, initial `approval_mode`, initial `unattended`, and session mode. New scheduled tasks default to `approval_mode=review` with `unattended=true` rather than `full_auto`. A task writes its `approval_mode` and `unattended` only when creating a new session (both for `session_mode=new` and when a `reuse` task creates its first session or allocates a fresh session after a workspace change). Reusing an existing session follows that session's current `approval_mode` and `unattended` across the scheduled run, any plugin continuations, async child result deliveries, restarts, and archive imports—without applying run-level overlays or mutating the session's saved settings. Editing a task's approval or unattended defaults affects only future newly created sessions. The session engine records tool effects and model usage as it does for interactive input.

### Outcomes

| Run condition | Execution status |
|---|---|
| Queued | `waiting` |
| Running or waiting for a child | `running` |
| Waiting for approval or an answer | `paused`, with `awaiting_approval` only for approval |
| Completed | `completed` |
| Aborted | `interrupted` |
| Other termination, including a budget pause | `failed` |

Settlement verifies the execution ID, records the result or error, and releases the active slot. An enabled schedule with another occurrence returns to waiting. Pausing a schedule prevents future dispatch. Interrupting accepted work requires a separate action.

## Session goals

The built-in `goal` plugin tracks one objective in a main session. Its qualified command is `goal:goal`. In the terminal, use `/goal` when the short name is unambiguous. Goal and Plan share the exclusive `primary_behavior` domain.

### Commands

- `/goal <objective>` creates a goal. Add `--token-budget N` before the objective to set a total allowance.
- `/goal status` reports the current state, objective, and known consumption.
- `/goal pause` stops automatic progress.
- `/goal resume` reactivates a paused, blocked, or exhausted goal. Supply a higher total budget or `--no-token-budget` if needed.
- `/goal replace <objective>` updates the objective and reactivates it while retaining consumption.
- `/goal cancel` releases the mode.

A new limit must exceed known consumption. A completed goal cannot be resumed or replaced.

### Automatic progress

`GetGoal` reads the objective, `CreateGoal` creates one, and `UpdateGoal` changes its status. The model is asked to correct gaps and verify each deliverable. A `complete` report should describe the outcome and evidence. A `blocked` report should explain what was achieved, why no authorized progress remains and what would allow work to resume. There is no minimum number of attempts.

The engine checks the activation, status transition and presence of a nonblank report. The model judges the evidence. A paused or blocked goal must successfully transition to `active` before work resumes.

The completion hook acts only on the goal held by that run. Reaching the limit sets `budget_exhausted`. Abnormal termination, unreliable usage under a finite budget, or an automatic turn without tool calls pauses the goal and records why. Otherwise, an active goal can schedule another input.

## Delegation to child agents

A main session can delegate a bounded task to a child session. `SpawnAgent` creates the delegation, `SendAgentMessage` sends instructions, and `InterruptAgent` requests cancellation. A child cannot create another child.

### Admission

An `AgentProfile` defines an ID, instructions, tools, and optional model, budget, `approval_mode` (`None` inherits the parent session at creation, or a fixed `ask`/`review`/`full_auto`), and `unattended` (`None` inherits the parent session at creation, or a fixed boolean). `SpawnPolicy` controls agent selection, permitted routes, execution modes, writes, and MCP access.

`SpawnAgent` requires `agent_id` and a nonempty `task`. It accepts a description, an execution mode, and up to 16 distinct resource references. An unavailable definition, model, or explicitly requested tool causes admission to fail.

### Identity and authority

A `DelegationRecord` links the root, parent, parent run, and child. A tool request also binds its batch and call. Reusing an idempotency key within a root requires the same request identity. A delegation progresses from `requested` to `running` and then to `completed`, `failed`, or `cancelled`. Closing the delegation is recorded separately.

`DelegatedAuthority` binds workspace, model, `approval_mode`, `unattended`, and permitted tools with their captured authorization requirements (`allow`, `review`, `ask`, `deny`). At delegation creation, `approval_mode` and `unattended` are resolved once uniformly across synchronous, asynchronous, model, and host spawns—taking the profile's fixed value when set, otherwise inheriting the parent session's current value—and written into the child session's `SessionMeta`. Once created, a subagent session's `approval_mode` and `unattended` are immutable (rejected by metadata update APIs) and unaffected by subsequent parent session edits, profile edits, idempotent spawn retries, restarts, or imports. Tool requirements in `effective_tools` are computed against the child's resolved settings while still enforcing `SpawnPolicy`, tool selection, and explicit user `deny`. When `SpawnPolicy.allow_write` is false, child agents retain `read_only` and `control` tools while excluding `state_changing` and `unknown` tools. A tool must match by name, identity, effect, and source. Current live policy can narrow a child's requirement along `allow < review < ask < deny` but can never widen it. The receiving session owns independent copies of shared files.

### Delivery and recovery

In `sync` mode the parent can suspend with `child_wait`. Completion resumes the matching call. In `async` mode the parent can continue immediately. The result returns as input with a stable identity.

Interrupting a queued child or a child waiting for an answer also releases a synchronous parent. A parent observing the agent tree sees the child return to running when an answer resumes work.

Only agent runs produce child results. Compaction leaves the previous result intact. Continuing a failed or paused child keeps its run ID and budget. If the parent already received that run's result, the continuation gets a separate delivery ID. The parent input and the delivery confirmation commit together, so recovery can retry without posting the result twice.

Use `delegation_id` to address the child. A follow-up queues work and a steering input can join the next eligible request. `SendAgentMessage` is authorized under the sending session's own policy (and tool override) and validates delegation ownership, handle validity, and child session availability. Sending `follow_up` or `steer` messages does not compare parent and child approval modes or alter either session's settings: the child executes under its own fixed session settings, and any returned result is processed by the parent under the parent's current session settings. A root window may display a child's pending interaction, but the answer must match the child's call.

Each session executes serially. The root budget includes descendant consumption. Recovery uses committed delegation, run, and delivery records to complete outstanding work. Interrupting a child leaves external effects intact.

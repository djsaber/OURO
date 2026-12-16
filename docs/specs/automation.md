# Scheduled tasks, goals and delegation

OURO can start work on a schedule, continue a session toward a goal or hand a bounded task to a child. The same permission checks apply in each case. Unattended operation determines how the engine handles a request that would normally require a person.

## Unattended execution

`ouro --afk` selects unattended operation for new terminal sessions. Use `ouro run --afk "List the project files"` for one request or `ouro session afk <session_id> on` for an existing session. Use `off` to disable it. Automated tasks support the same policy.

AFK combines `approval_mode=auto` with `interaction_mode=unattended`. Setting only `--approval-mode auto` can still leave work waiting for a human answer.

- A denial, invalid argument, or mode restriction still blocks the call.
- An eligible approval is resolved with `resolved_by=host_policy` and `resolver_id=ouro.afk`.
- A resumable tool that declares `supports_unattended` receives a resolution with `kind=unattended`. The engine checks permission again before resuming.
- A tool without that capability, or one that asks again on resume, returns `UserInputUnavailable` to the model. No human answer is recorded.

An `ask_user_requested` event with `will_suspend=false` indicates that the run will proceed without waiting for a person. The tool decides how to handle that outcome. Child waits, budget limits, cancellation, and service failures still apply. Check the workspace, writable paths, credentials, and enabled plugins before using AFK.

## Scheduled tasks

A task is an editable schedule. An execution is a single claimed occurrence. The local engine checks for due work while it runs. An operating system timer does not launch OURO on its behalf.

### Schedule

`TaskRecord` stores the task ID, revision, enabled state, next run time, and active execution ID. Updates check the revision. Each occurrence can be claimed once. A `TaskExecution` captures the schedule revision, planned time, target settings, session, and run. Edits leave accepted work intact.

`starts_at` and optional `ends_at` carry time zones. The end cannot precede the start. The `at` field specifies local hours and minutes in `timezone`.

- Frequencies are `hourly`, `daily`, `weekdays`, `weekly`, `monthly`, and `custom`. A custom interval is an integer from 1 to 10,000 minutes, hours, days, weeks, or months.
- Minutes and hours measure elapsed time. Calendar schedules use local time. Weekdays run from Monday (0) to Sunday (6).
- Skip nonexistent local times and months without the requested day. A repeated local time runs only on its first occurrence.

### Dispatch

`dispatch_due` skips tasks with an active execution. With `session_mode=new`, each occurrence gets a session. With `reuse`, a task can use its last session and waits if that session is busy.

The target specifies the instruction, workspace, model, reasoning, approval policy, and session mode. AFK combines automatic approval with unattended interaction. The session engine records tool effects and model usage as it does for interactive input.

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

`GetGoal` reads the objective, `CreateGoal` creates one, and `UpdateGoal` reports progress and evidence. An active goal can become `complete` or `blocked`. Tool results must match the current activation.

The completion hook acts only on the goal held by that run. Reaching the limit sets `budget_exhausted`. Abnormal termination, unreliable usage under a finite budget, or an automatic turn without tool calls pauses the goal and records why. Otherwise, an active goal can schedule another input.

## Delegation to child agents

A main session can delegate a bounded task to a child session. `SpawnAgent` creates the delegation, `SendAgentMessage` sends instructions, and `InterruptAgent` requests cancellation. A child cannot create another child.

### Admission

An `AgentProfile` defines an ID, instructions, tools, and optional model and budget. `SpawnPolicy` controls agent selection, permitted routes, execution modes, writes, and MCP access. Settings use revisions to prevent concurrent changes from silently replacing one another.

`SpawnAgent` requires `agent_id` and a nonempty `task`. It accepts a description, an execution mode, and up to 16 distinct resource references. An unavailable definition, model, or explicitly requested tool causes admission to fail.

### Identity and authority

A `DelegationRecord` links the root, parent, parent run, and child. A tool request also binds its batch and call. Reusing an idempotency key within a root requires the same request identity. A delegation progresses from `requested` to `running` and then to `completed`, `failed`, or `cancelled`. Closing the delegation is recorded separately.

`DelegatedAuthority` binds workspace, model, approval and interaction settings, and permitted tools. A tool must match by name, identity, effect, and source. Current policy may narrow those permissions. The receiving session owns independent copies of shared files.

### Delivery and recovery

In `sync` mode the parent can suspend with `child_wait`. Completion resumes the matching call. In `async` mode the parent can continue immediately. The result returns as input with a stable identity.

Interrupting a queued child or a child waiting for an answer also releases a synchronous parent. A parent observing the agent tree sees the child return to running when an answer resumes work.

Only agent runs produce child results. Compaction leaves the previous result intact. Continuing a failed or paused child keeps its run ID and budget. If the parent already received that run's result, the continuation gets a separate delivery ID. The parent input and the delivery confirmation commit together, so recovery can retry without posting the result twice.

Use `delegation_id` to address the child. A follow-up queues work and a steering input can join the next eligible request. A root window may display a child's pending interaction, but the answer must match the child's call.

Each session executes serially. The root budget includes descendant consumption. Recovery uses committed delegation, run, and delivery records to complete outstanding work. Interrupting a child leaves external effects intact.

# Scheduled tasks, goals and delegation

OURO can start work on a schedule, continue a session toward a goal or hand a bounded task to a child. The same permission checks apply in each case. Unattended operation determines how the engine handles a request that would normally require a person.

## Unattended execution

AFK combines `approval_mode=auto` with `interaction_mode=unattended`. Switching it on or off leaves the system prompt and past tool results unchanged. The policy applies when a tool needs approval or asks for input. Changing the setting does not resolve an existing wait.

| Command | Effect |
|---|---|
| `ouro --afk` | Start new terminal sessions in AFK mode. |
| `ouro run --afk "List the project files"` | Save AFK mode on the new session or the session selected by `--session`, then submit the request. |
| `ouro session afk <session_id> on` | Enable AFK for an existing session. |
| `ouro session afk <session_id> off` | Restore inherited tool approval and interactive questions. |
| `/approval afk` in the terminal | Enable automatic approval and unattended work. |
| `/approval auto` in the terminal | Enable automatic approval and interactive questions. |

The CLI option `run --approval-mode auto` changes only tool approval. On an existing AFK session, use `session afk <session_id> off` to restore interactive questions.

- A denial, invalid argument, or mode restriction still blocks the call.
- Eligible tools run automatically. If a call still requires approval, the engine records `resolved_by=host_policy` and `resolver_id=ouro.afk`.
- Only the built-in `AskUser` returns the AFK guidance. Its tool result tells the agent that the user is away and asks it to decide from context within the authorized scope. The call completes immediately without recording a human answer.
- A resumable tool that declares `supports_unattended` receives a resolution with `kind=unattended`. The engine checks permission again before resuming. For example, `ExitPlanMode` applies its own plan confirmation policy.
- Other tools that require user input return `UserInputUnavailable`. The same applies if a tool asks again on resume.

An `ask_user_requested` event with `will_suspend=false` indicates that the run will proceed without waiting for a person. Child waits, budget limits, cancellation, and service failures still apply. Check the workspace, writable paths, credentials, and enabled plugins before using AFK.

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

The target specifies the instruction, workspace, model, reasoning, approval policy, and session mode. Scheduled tasks default to [AFK](#unattended-execution). The session engine records tool effects and model usage as it does for interactive input.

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

An `AgentProfile` defines an ID, instructions, tools, and optional model and budget. `SpawnPolicy` controls agent selection, permitted routes, execution modes, writes, and MCP access.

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

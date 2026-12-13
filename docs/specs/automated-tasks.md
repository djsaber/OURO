# Scheduled tasks and executions

A task is an editable schedule. An execution is a single claimed occurrence. The local engine checks for due work while it runs. An operating system timer does not launch OURO on its behalf.

## Schedule

`TaskRecord` stores the task ID, revision, enabled state, next run time, and active execution ID. Updates check the revision. Each occurrence can be claimed once. A `TaskExecution` captures the schedule revision, planned time, target settings, session, and run. Edits leave accepted work intact.

`starts_at` and optional `ends_at` carry time zones. The end cannot precede the start. The `at` field specifies local hours and minutes in `timezone`.

- Frequencies are `hourly`, `daily`, `weekdays`, `weekly`, `monthly`, and `custom`. A custom interval is an integer from 1 to 10,000 minutes, hours, days, weeks, or months.
- Minutes and hours measure elapsed time. Calendar schedules use local time. Weekdays run from Monday (0) to Sunday (6).
- Skip nonexistent local times and months without the requested day. A repeated local time runs only on its first occurrence.

## Dispatch

`dispatch_due` skips tasks with an active execution. With `session_mode=new`, each occurrence gets a session. With `reuse`, a task can use its last session and waits if that session is busy.

The target specifies the instruction, workspace, model, reasoning, approval policy, and session mode. AFK combines automatic approval with unattended interaction. The session engine records tool effects and model usage as it does for interactive input.

## Outcomes

| Run condition | Execution status |
|---|---|
| Queued | `waiting` |
| Running or waiting for a child | `running` |
| Waiting for approval or an answer | `paused`, with `awaiting_approval` only for approval |
| Completed | `completed` |
| Aborted | `interrupted` |
| Other termination, including a budget pause | `failed` |

Settlement verifies the execution ID, records the result or error, and releases the active slot. An enabled schedule with another occurrence returns to waiting. Pausing a schedule prevents future dispatch. Interrupting accepted work requires a separate action.

# Session goals

The built-in `goal` plugin tracks one objective in a main session. Its qualified command is `goal:goal`. In the terminal, use `/goal` when the short name is unambiguous. Goal and Plan share the exclusive `primary_behavior` domain.

## Commands

- `/goal <objective>` creates a goal. Add `--token-budget N` before the objective to set a total allowance.
- `/goal status` reports the current state, objective, and known consumption.
- `/goal pause` stops automatic progress.
- `/goal resume` reactivates a paused, blocked, or exhausted goal. Supply a higher total budget or `--no-token-budget` if needed.
- `/goal replace <objective>` updates the objective and reactivates it while retaining consumption.
- `/goal cancel` releases the mode.

A new limit must exceed known consumption. A completed goal cannot be resumed or replaced.

## Automatic progress

`GetGoal` reads the objective, `CreateGoal` creates one, and `UpdateGoal` reports progress and evidence. An active goal can become `complete` or `blocked`. Tool results must match the current activation.

The completion hook acts only on the goal held by that run. Reaching the limit sets `budget_exhausted`. Abnormal termination, unreliable usage under a finite budget, or an automatic turn without tool calls pauses the goal and records why. Otherwise, an active goal can schedule another input.

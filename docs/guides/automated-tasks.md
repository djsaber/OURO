# Schedule a task

The local engine schedules tasks for one OURO home. Keep the machine awake and the engine available when a task is due. Tasks default to unattended operation. Review the workspace and tool permissions before allowing a task to run without supervision.

## Create and verify a task

1. Press `Ctrl+T` in the terminal or open Tasks from `Ctrl+P`.
2. Create a task with an existing working directory and a specific instruction. For a first test, try “List the most recently edited documents and summarize the changes.”
3. Select a model, reasoning settings, and approval policy. If you require human approval, arrange for someone to check pending requests.
4. Choose the frequency, time zone, start time, and optional end time. Reuse a session to retain context or start a new one for each occurrence.
5. Save the task and check its next execution time. After it runs, open the history entry to inspect the session, tool calls, and usage.

## Pause or troubleshoot

Pausing prevents future starts. Abort any accepted execution separately. Finish active work before deleting the task.

If a task appears late, check the engine, enabled state, time zone, workspace, credentials, and whether the target session is busy. A recurring task can show its next scheduled time immediately after completion. Check history for the result of an individual occurrence.

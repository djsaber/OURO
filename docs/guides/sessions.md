# Manage sessions, files and scheduled work

A session holds a conversation and its files. A run is one attempt to process input in that session. Windows connected to the same home share messages, live output, and pending approvals. Closing a window can leave a run active in the local engine.

## Reopen a session

Run the commands from one directory. Replace `<session_id>` with an ID returned by the first command.

```bash
ouro session list --home ./.ouro-dev --no-archived
ouro session show <session_id> --home ./.ouro-dev
ouro --home ./.ouro-dev --session <session_id>
```

In the terminal, use `/btw` for a side conversation based on committed context. Its transcript shows only the side conversation. Switch nodes with `Alt+Left` and `Alt+Right`. Use `/fork` to keep an independent branch.

## Edit or continue

- Use `/unqueue` to recover input that the engine has not yet consumed.
- In an idle main session, use `/edit` to select a user message or `/edit #3` to select a specific one. The editor restores the text and references. Press `Esc` to return to the original draft.
- You can also edit a scheduled prompt in its session. The change applies only to that conversation. Future runs still use the prompt saved in the task settings.
- Pressing `Enter` replaces the selected message and discards subsequent history. File changes, other external effects, and charges remain. Fork first if you need both versions.
- Use `/continue` to resume eligible work after fixing credentials or a budget limit. Send a new message to start a different task.

If another window changed the history, reopen the session and verify the target before editing again.

## Review or stop work

Inspect the tool name and arguments with `session show` or in the terminal. Choose one action.

```bash
ouro approve <session_id> --home ./.ouro-dev
ouro reject <session_id> --reason "Revise the arguments" --home ./.ouro-dev
ouro abort <session_id> --home ./.ouro-dev
```

Answer questions in the terminal. A normal follow-up waits in the queue. To steer a running session at its next eligible model request, use `ouro run --home ./.ouro-dev --session <session_id> --queue-mode steer "Check the tests first"`.

Use `/approval auto` to approve eligible tools while keeping questions interactive. Use `/approval afk` for [unattended work](../specs/automation.md#unattended-execution). When the agent calls `AskUser`, OURO tells it you are away and asks it to decide from context. Switch back to `/approval auto` to answer future questions yourself.

## Attach and retrieve files

Use `@file` in the terminal to reference a local path. To keep a separate copy, import a file into the session. Replace `<resource_id>` with the returned ID. Model support for file content depends on the selected endpoint.

```bash
ouro resource import <session_id> ./context.txt --home ./.ouro-dev
ouro resource list <session_id> --home ./.ouro-dev
ouro run --session <session_id> --resource <resource_id> --home ./.ouro-dev "Summarize the attachment"
ouro resource export <session_id> <resource_id> ./copy.txt --home ./.ouro-dev
```

You can edit the session copy directly at `./.ouro-dev/resources/<session_id>/<resource_id>/context.txt`. Each upload keeps its original filename in a separate directory. Keep that path in place so OURO can find the file on the next read.

## Inspect and maintain history

```bash
ouro session messages <session_id> --cursor 0 --limit 100 --json --home ./.ouro-dev
ouro session summary <session_id> --home ./.ouro-dev
ouro session context <session_id> --home ./.ouro-dev
ouro session compact <session_id> --home ./.ouro-dev
```

Adding `--content` to `session context` can reveal private request content. Inspect it before sharing. Compaction may call a model and incur charges.

Use `session archive` to organize the list. `session remove` moves the confirmed session tree and its resources to trash. Check the member list again if the tree changes before confirmation.

## Check delegation settings

Before delegating a task, inspect the available agent definitions, tools, and routing policy. To inspect a session tree, replace `<session_id>` with its actual ID.

```bash
ouro agent definition list --home ./.ouro-dev
ouro agent definition tools --home ./.ouro-dev
ouro config agents --home ./.ouro-dev
ouro agent tree <session_id> --home ./.ouro-dev
```

## Schedule a task

The local engine schedules tasks for one OURO home. Keep the machine awake and the engine available when a task is due. Tasks default to unattended operation. Review the workspace and tool permissions before allowing a task to run without supervision.

### Create and verify a task

1. Press `Ctrl+T` in the terminal or open Tasks from `Ctrl+P`.
2. Create a task with an existing working directory and a specific instruction. For a first test, try “List the most recently edited documents and summarize the changes.”
3. Select a model, reasoning settings, and approval policy. If you require human approval, arrange for someone to check pending requests.
4. Choose the frequency, time zone, start time, and optional end time. Reuse a session to retain context or start a new one for each occurrence.
5. Save the task and check its next execution time. After it runs, open the history entry to inspect the session, tool calls, and usage.

### Pause or troubleshoot

Pausing prevents future starts. Abort any accepted execution separately. Finish active work before deleting the task.

If a task appears late, check the engine, enabled state, time zone, workspace, credentials, and whether the target session is busy. A recurring task can show its next scheduled time immediately after completion. Check history for the result of an individual occurrence.

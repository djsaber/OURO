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

## Bring context into another conversation

Open `/btw` again from a side conversation to start a sibling from the main conversation's latest complete history. Only the main conversation and independent branches can delegate work in this group.

Type `@session ` in the composer. Filter by title or ID, then press `Enter` to attach a conversation. From the main conversation you can choose its sides. From a side the main conversation appears first, followed by siblings. The selected title stays with your draft. You can send a reference on its own. Use `Enter` to queue a follow-up or `Ctrl+G` to steer.

The engine takes a snapshot when it consumes the input. A repeated reference brings in only new progress. To revisit an older decision, ask the model to use `ReadSession` with an explicit range. Use `ListSessions` to find sessions elsewhere in the same workspace or home. Both tools can read across conversations without asking for approval.

The main conversation receives no automatic updates. On your next input in a side conversation, the model can see a short notice that the main conversation advanced. Attaching the main conversation gives the model a preview instead. Use `/context` to inspect what the model sees.

You can also attach a side by ID or refer back to its main conversation from the CLI.

```bash
ouro run --session <main_id> --session-ref <side_id> "Apply the decision we reached"
ouro run --session <side_id> --session-ref main --queue-mode steer "Check the latest changes"
```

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

For questions with choices, use the arrow keys and `Enter` or press a choice number. For multiple selections, toggle choices with `Space` or their numbers. Press `Tab` or click the input to type your own reply. `Enter` submits it along with any checked choices. `Esc` or `Tab` discards the text and returns to the choices. Questions without choices open directly in the input. Your conversation draft stays separate.

Scroll long questions with `Alt+↑` / `Alt+↓` or `Page Up` / `Page Down`, even while typing a reply. Use `←` and `→` to revisit answered questions and change your answers before submitting the last one. In a text-only question, these keys switch questions when the input is empty.

A normal follow-up waits in the queue. To steer a running session at its next eligible model request, use `ouro run --home ./.ouro-dev --session <session_id> --queue-mode steer "Check the tests first"`.

When a tool needs approval, inspect its full JSON arguments with `Alt+↑` / `Alt+↓` or `Page Up` / `Page Down`. Use the arrows and `Enter`, or press the number beside a choice.

- **Allow** runs this call once.
- **Allow for session** also allows future calls to this tool with different arguments, including when you configured `ask`. The grant survives reconnects and restarts. Tool and group denials and workflow guards still apply. Subagents offer only per-call decisions.
- **Deny** rejects this call alone. To explain why, press `Tab` or click the input below the choices. Type a reason and press `Enter`. A blank reason does nothing. Press `Esc` or `Tab` to discard the reason and return to the choices. Your conversation draft stays intact.

Open `/approval` or click the approval indicator. Select **Revoke** beside a registered tool to remove its session grant. These rows appear only while grants exist.

To change the mode, open the same menu. Choose `ask` (the default), `review` or `auto`. In `review`, the configured reviewer can approve eligible calls. The terminal label `auto` means `full_auto`. Enter applies the highlighted option immediately, even if you typed only a prefix.

To step away while keeping the same approval mode, press Tab in the approval menu or type `/approval away on`. The status line shows both settings, for example `review/away`. OURO declines new requests for human approval and tells the agent to handle new `AskUser` questions from context. Existing approvals and questions stay pending. Use `/approval away off` to answer future requests yourself.

**AFK changes both settings.** The CLI command `ouro session afk <session_id> on` and the terminal command `/approval auto/away` select `full_auto` and enable [unattended execution](../specs/automation.md#unattended-execution). The CLI command `ouro session afk <session_id> off` resets the session to interactive `ask`, even if you previously used `review`.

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

Before delegating a task, inspect the available agent definitions, tools, and routing policy. Each agent definition defaults to inheriting the parent session's `approval_mode` and `unattended` at creation time, or can pin fixed values (`--approval-mode`, `--unattended` / `--no-unattended` / `--inherit-unattended`) applied when new subagent sessions are created. To inspect a session tree, replace `<session_id>` with its actual ID.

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
2. Create a task with an existing working directory and a specific instruction. The engine saves the absolute directory when you configure the task. Use an absolute path if several terminals share the engine. For a first test, try “List the most recently edited documents and summarize the changes.”
3. Select a model, reasoning settings, and initial approval and unattended settings (applied when creating a new session). If you require human approval, arrange for someone to check pending requests.
4. Choose the frequency, time zone, start time, and optional end time. Reuse a session to retain context (reused sessions follow that session's current approval and unattended settings) or start a new one for each occurrence. Changing a reused task's workspace starts a fresh session for the new directory.
5. Save the task and check its next execution time. After it runs, open the history entry to inspect the session, tool calls, and usage.

### Pause or troubleshoot

Pausing prevents future starts. Abort any accepted execution separately. Finish active work before deleting the task.

If OURO pauses an older task because it cannot verify the workspace, open **Edit**, specify the absolute directory, save, then choose **Resume**. Check **History** for interrupted work before scheduling another run.

If a task appears late, check the engine, enabled state, time zone, workspace, credentials, and whether the target session is busy. A recurring task can show its next scheduled time immediately after completion. Check history for the result of an individual occurrence.

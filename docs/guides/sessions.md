# Manage sessions and files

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

## Attach and retrieve files

Use `@file` in the terminal to reference a local path. To keep a separate copy, import a file into the session. Replace `<resource_id>` with the returned ID. Model support for file content depends on the selected endpoint.

```bash
ouro resource import <session_id> ./context.txt --home ./.ouro-dev
ouro resource list <session_id> --home ./.ouro-dev
ouro run --session <session_id> --resource <resource_id> --home ./.ouro-dev "Summarize the attachment"
ouro resource export <session_id> <resource_id> ./copy.txt --home ./.ouro-dev
```

## Inspect and maintain history

```bash
ouro session messages <session_id> --cursor 0 --limit 100 --json --home ./.ouro-dev
ouro session summary <session_id> --home ./.ouro-dev
ouro session context <session_id> --home ./.ouro-dev
ouro session compact <session_id> --home ./.ouro-dev
```

Adding `--content` to `session context` can reveal private request content. Inspect it before sharing. Compaction may call a model and incur charges.

Use `session archive` to organize the list. `session remove` moves the confirmed session tree and its resources to trash. Check the member list again if the tree changes before confirmation.

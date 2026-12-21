# Back up and restore OURO data

An archive is a ZIP file for one kind of data. Keep it private. It may contain conversations, attachments, literal keys, headers, and environment settings. Managed login credentials stay on the original machine.

## Move sessions to another home

Finish active runs and tasks in the selected trees. Write the archive outside OURO's managed directories. Use a separate target home to check the result before replacing anything.

```bash
ouro data export --kind sessions --home ./.ouro-dev --path sessions.zip
ouro data import --kind sessions --home ./restored --path sessions.zip
ouro session list --home ./restored
```

Omit `--id` for all sessions or repeat it to select several. Selecting a child includes its main session, siblings, delegation records, and files. A fork can travel independently of its source. The archive includes messages, runs, summaries, checkpoints, and plugin state. Workspace files, installed plugins, schedules, and the global usage ledger stay behind.

Import preserves IDs and skips existing trees by default. The terminal UI always skips existing trees. To replace a tree, close clients and wait for the destination engine to stop, then run `ouro data import --kind sessions --home ./restored --path sessions.zip --replace`. This removes children absent from the archive. OURO rejects active targets and conflicting identities across trees. Check the result for unresolved models, tools, or plugins before resuming a session. Importing history never starts a run.

## Move settings or skills

Choose one kind per command. Configuration kinds are `providers`, `provider-templates`, `mcp`, `agents`, and `prompts`.

```bash
ouro data export --kind providers --path providers.zip
ouro data import --kind providers --path providers.zip --home ./restored
ouro data export --kind skills --path skills.zip
ouro data import --kind skills --path skills.zip --home ./restored
```

A nonempty configuration requires explicit `--replace`. This replaces the entire selected configuration. Recreate environment variables and sign in again on the destination. Follow any restart instructions in the result.

Skill archives contain packages under `OURO_HOME/skills`, including scripts and resources. Use `--id` with a listed document path or an unambiguous name. An existing folder requires `--replace` and retains its local enablement setting.

## Use the terminal

Type `/export` to export the open session. For other transfers, press `Ctrl+P` and open **Data transfer**. Choose a file, review the selection and conflict policy, then confirm. One transfer can run at a time. Closing the menu leaves it running. Reopen **Data transfer** to check progress and results.

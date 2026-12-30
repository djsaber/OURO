# Extend OURO with skills, plugins and MCP

Choose the smallest extension that fits the task. Project instructions apply across a workspace. Skills add instructions on demand. A plugin runs trusted Python code in the engine. A Model Context Protocol (MCP) server exposes tools from a separate process or service.

## Project instructions and skills

Review the instructions before use and keep credentials out of them.

### Set project instructions

The built-in `agent_context` plugin loads `AGENTS.md` from the user's `.agents` directory, the OURO home, and each directory from the Git root down to the session workspace. More specific instructions take precedence. Outside a Git repository the project search stops at the workspace. The combined limit is 32 KiB.

Use project instructions for shared constraints, deliverables and checks that are specific to the repository. For example, “For storage changes, preserve existing records. Include a regression test that opens an older database and verifies the records after restart.” The [default prompt](running.md#customize-the-prompt) already asks the model to correct and recheck its work.

### Install a skill

Create a folder such as `team-review` under `OURO_HOME/skills` for personal use or `.ouro/skills` in the workspace for project use. Put a `SKILL.md` file directly inside it. Give the file a YAML header and instructions.

```markdown
---
name: review
description: Check a proposed change for missing tests.
---

Report gaps in coverage for the changed behavior. For each gap, identify a failure a user
could encounter and an assertion that would catch it. Check existing tests before reporting it.
```

Use the same home and workspace to locate, inspect, and enable the package.

```bash
ouro skills roots
ouro skills list
ouro skills show team-review
ouro skills validate ./path/to/team-review --json
ouro skills disable team-review
ouro skills enable team-review
```

Commands use the folder name and default to the OURO user directory. For another source, run `ouro skills roots --workspace PATH` and pass its exact `--scope` and the same workspace to the command. Use `--scope plugin:<plugin_id>` for an active plugin.

### Select a skill

Press `Ctrl+S` to manage packages. Open Skill sources from Actions to control OURO, Agents, Codex, and Claude discovery at user or project scope. `ouro config skills --json` shows the current roots. Disabling a plugin skill leaves its tools available.

Type `@skill` followed by a space at the start of the composer. Use the arrow keys to move, `Space` to select several items, `Enter` to add them, or `Esc` to cancel. Verify the source when names repeat. From the CLI, use `ouro run --skill review "Check the patch"`. Repeat `--skill` to activate more than one skill.

The next model request sees the current catalog. Explicit selections load the instructions at submission. An unavailable package leaves the draft editable. Accepted input retains its instructions across queuing and retries. Editing and resubmitting reads the current files.

## Install and manage plugins

An OURO home has one installation and one configuration per plugin ID. A user package runs Python in the engine process when enabled. Use a package whose code you trust.

### Built-in plugins

Use `ouro plugin list` to see which plugins are active and `ouro plugin commands` to see their commands.

| Plugin ID | Purpose | Session command |
|---|---|---|
| `agent_context` | Project instructions and runtime context | — |
| `goal` | Track a session goal | `goal:goal` |
| `plan` | Plan mode and review | `plan:plan` |

### Install and use a command

Start in a directory with no `starter` folder. Create a package, validate it, and enable it in a separate home. The last command should return `Hello, world!`.

```bash
ouro plugin scaffold ./starter --plugin-id dev.example.starter --name "Starter"
ouro plugin validate ./starter --json
ouro plugin install ./starter --home ./.ouro-dev
ouro plugin enable dev.example.starter --home ./.ouro-dev
ouro plugin commands --home ./.ouro-dev
ouro plugin run-command dev.example.starter:hello world --home ./.ouro-dev
```

Use `ouro plugin show dev.example.starter --home ./.ouro-dev` to inspect this installation. A session command also takes `--session SESSION_ID`. A standalone command can run without creating a session. In the TUI, open Plugins to inspect packages or change activation.

### Configure a plugin

In the terminal, open **Manage plugins**, choose an installed plugin, and open **Settings**. Edit values in the form or JSON editor. Choose **Check settings** to validate the draft and **Apply** to publish it.

To try file editing from the CLI, run these commands from the OURO repository root. Edit `draft.json` after exporting it. Inspect the preview before running the final command.

```bash
ouro plugin install ./examples/plugins/configuration-playground --home ./.ouro-dev
ouro plugin configuration dev.ouro.configuration_playground --home ./.ouro-dev --export ./draft.json
ouro plugin configure dev.ouro.configuration_playground --home ./.ouro-dev --file ./draft.json --preview
ouro plugin configure dev.ouro.configuration_playground --home ./.ouro-dev --file ./draft.json
```

The exported draft contains the owner ID, values and credential bindings. Public output masks inline credentials. Explicit export includes their saved values in a private file. An environment reference takes the form `env:VARIABLE`. The plugin resolves it in the engine process.

### Update or remove an installation

Replace `./updated-starter` with a package containing the same plugin ID. Run the first command to update it. The next two commands disable and uninstall it.

```bash
ouro plugin update dev.example.starter ./updated-starter --home ./.ouro-dev
ouro plugin disable dev.example.starter --home ./.ouro-dev
ouro plugin remove dev.example.starter --home ./.ouro-dev
```

Update checks the package against the owner's saved configuration. When enabled, the engine prepares the candidate registration before publishing it. A failed update leaves the current package available. Requests already using a package finish with the code they acquired. New requests use the published catalog.

Uninstall removes the owner's installation and configuration. Private files stay under `extensions/data/OWNER`. Use `ouro plugin purge-data OWNER --home ./.ouro-dev` only if you also want to delete that directory. Built-in packages support enable and disable.

## Connect an MCP server

A stdio server runs a command on your machine. An HTTP server receives requests over the network. Verify the command, destination, and files the server can access before enabling it. In the default `ask` mode, MCP tools require approval unless local policy or a trusted read-only classification allows them.

### Add a server

In the terminal, press `Ctrl+P` and choose **+ server** in the **MCP** group. Enter a unique display name and choose a connection type. Turn on **Connect on startup** to connect in the background. Settings are stored in `config/mcp.json` under the selected home.

The following shell examples use a test home. The local example requires `npx` and may download the package. Replace the remote URL and set `MCP_AUTHORIZATION` to the complete header value, including the authentication scheme.

```bash
ouro mcp set "Filesystem" --home ./.ouro-dev \
  --command npx --arg=-y --arg=@modelcontextprotocol/server-filesystem --arg=. \
  --auto-start

ouro mcp set "Remote MCP" --home ./.ouro-dev \
  --transport http --url https://mcp.example.com/mcp \
  --credential Authorization=env:MCP_AUTHORIZATION --auto-start

ouro mcp list --home ./.ouro-dev
ouro mcp show "Remote MCP" --home ./.ouro-dev --json
ouro mcp check "Remote MCP" --home ./.ouro-dev --json
ouro mcp set "Remote MCP" --name "Remote tools" --home ./.ouro-dev
ouro mcp remove "Remote tools" --home ./.ouro-dev
```

The last two commands demonstrate renaming and removing the remote entry. Names are case-sensitive after trimming. Quote names containing spaces. Use `--arg=VALUE` when a child argument begins with a dash.

### Change settings

`set` updates the matching entry or creates it. Renaming preserves its identity. Repeating an option such as `--arg`, `--env`, `--inherit-env`, `--header`, or `--credential` replaces the corresponding collection. Clear it explicitly with `--clear-args`, `--clear-env`, `--clear-inherit-env`, `--clear-headers`, or `--clear-credentials`.

Credential keys identify child environment variables for stdio and request headers for HTTP or SSE. Prefer `env:` references. An `inline:` value is stored in plain text even though CLI output masks it.

### Check a connection

`mcp check` makes a temporary connection without changing the enabled state. Exit code 2 indicates invalid configuration and 3 indicates connection failure. Open **MCP servers** to check the status, connect, refresh tools, reconnect, or disconnect. An unavailable server leaves unrelated work usable.

## Control tool access and execution

Skills use the session's tool permissions. The examples below change settings in `./.ouro-dev`. Use the detected shell name, typically PowerShell on Windows or Bash on POSIX.

```bash
ouro config permissions --home ./.ouro-dev --tool PowerShell --policy ask
ouro config permissions --home ./.ouro-dev --tool Write --policy deny
ouro config permissions --home ./.ouro-dev --plugin dev.example.plugin --policy ask
ouro config permissions --home ./.ouro-dev --reviewer builtin.rules --reviewer-timeout 10
ouro config tool-execution --home ./.ouro-dev --mode parallel --max-concurrency 4 --max-output-chars 100000
ouro config queued-inputs --home ./.ouro-dev --consumption-mode all-at-once
ouro config run-budget --home ./.ouro-dev --max-model-rounds 50
ouro config skills --home ./.ouro-dev --disable-domain codex --disable-granularity project
```

# Start and configure OURO

Run `ouro` for the full-screen terminal or `ouro run` for a single request. A fresh OURO home (the directory that stores settings and sessions) uses the built-in Faux provider until you configure a model. Faux returns a fixed response for offline testing.

## Select a home

A home contains the configuration, an `ouro.db` database for history, tasks, and usage, and a `resources/` directory for files. OURO chooses the path from `--home`, then `OURO_HOME`, then `~/.ouro`. Use an absolute path when working from several directories.

Run these commands in the same directory. Exit the terminal with `Ctrl+Q` before running the next command. Replace `<session_id>` with an ID from the list.

```bash
ouro --home ./.ouro-dev
ouro run --home ./.ouro-dev --print "hello"
ouro run --home ./.ouro-dev --json "hello"
ouro session list --home ./.ouro-dev
ouro --home ./.ouro-dev --session <session_id>
```

## Select a workspace

The workspace determines where the session resolves relative paths. On the welcome page, type `/workspace` to choose a recent directory or `/workspace <path>` to enter one. `/workspace clear` clears the recent list. Existing sessions keep their original workspace. Press `Ctrl+N` to start a new one.

Press `Ctrl+P` for actions, `F1` for help, and `Ctrl+O` for sessions. `Ctrl+C` copies a selection or requests cancellation when nothing is selected. `Ctrl+Q` closes the window.

## Configure a home

Each home stores its settings under `config/`. Use `--home` to select the intended home before making changes. Commands and terminal menus validate changes before saving them.

### Find a setting

- `config.json` holds tool permissions, execution limits, budgets, queued input, compaction, and skill discovery.
- `providers.json` holds model providers, endpoints, default routes, and credential references.
- `provider-templates.json` holds optional user template overrides and custom templates (absent by default).
- `mcp.json` defines external tool servers.
- `agents.json` defines agents and delegation rules.
- `prompts.json` contains replacement and additional instructions.
- `tui.json` stores display preferences, draft settings, and recent choices.

Use `ouro config --help` to find a command. If a file fails validation, check the path and field in the error before restoring a backup. Configuration output can contain local paths, personal instructions, and credential references.

### Change output limits

The model endpoint and the compaction summary have separate output limits. Use `ouro provider show --home ./.ouro-dev` to identify the provider and endpoint. Replace both placeholders below to clear the endpoint limit and return summary sizing to automatic mode.

```bash
ouro provider endpoint update <provider_id> <endpoint_id> --max-output-tokens none --home ./.ouro-dev
ouro config compaction --max-output-tokens auto --home ./.ouro-dev
```

The model and protocol can still impose limits. Saving a setting leaves active requests and completed tool actions intact. Sessions, delegated work, and scheduled tasks may have explicit settings of their own.

### Customize the prompt

By default, OURO asks the model to check each deliverable against the requested outcome, fix gaps and verify the result before answering. For example, “Fix CSV export and show that names containing commas survive a round trip. Preserve the column order.” The model can choose how to check this and report any missing evidence.

This self-check runs within the ordinary conversation. It adds no mandatory second model call. The model's ability to verify a result depends on the available tools and evidence. Use [Goal](../specs/automation.md#session-goals) for automatic continuation across turns. Tool approvals and budgets still apply.

Use an addition to keep the default behavior and include your own criteria. An enabled replacement supplies the whole base instruction. `ouro run --system-prompt` overrides that base for the invocation. Enabled additions follow in order. Descriptions identify entries in the editor. The model receives the text.

```bash
ouro config prompt --help
ouro config prompt add addition --home ./.ouro-dev --description "CSV exports" --text "Check that CSV exports preserve column order and quoted values." --enabled
ouro config prompt list --home ./.ouro-dev
```

In the terminal, press `Ctrl+P` and open Prompts to review or disable an entry.

## Welcome styles

The base package includes Still. For animated styles, use the command that matches your installer and Python environment.

```bash
uv tool install --python 3.14 "ouro-agent[themes]"
python -m pip install "ouro-agent[themes]"
```

Restart the terminal, press `Ctrl+P`, open Theme, and select Welcome style. The color scheme is independent of the welcome animation. A missing extension leaves the saved preference intact and displays a static page.

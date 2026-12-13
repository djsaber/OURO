# Start OURO and choose a workspace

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

## Welcome styles

The base package includes Still. For animated styles, use the command that matches your installer and Python environment.

```bash
uv tool install --python 3.14 "ouro-agent[themes]"
python -m pip install "ouro-agent[themes]"
```

Restart the terminal, press `Ctrl+P`, open Theme, and select Welcome style. The color scheme is independent of the welcome animation. A missing extension leaves the saved preference intact and displays a static page.

## Check delegation settings

Before delegating a task, inspect the available agent definitions, tools, and routing policy. Use the current revision when changing settings that require one. To inspect a session tree, replace `<session_id>` with its actual ID.

```bash
ouro agent definition list --home ./.ouro-dev
ouro agent definition tools --home ./.ouro-dev
ouro config agents --home ./.ouro-dev
ouro agent tree <session_id> --home ./.ouro-dev
```

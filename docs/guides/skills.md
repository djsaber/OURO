# Use project instructions and skills

Project instructions apply to every model request in a workspace. A skill is a package that a user or agent can select for a particular task. Both can influence the model. Review their contents and keep credentials out of them.

## Set project instructions

The built-in `agent_context` plugin loads `AGENTS.md` from the user's `.agents` directory, the OURO home, and each directory from the Git root down to the session workspace. More specific instructions take precedence. Outside a Git repository the project search stops at the workspace. The combined limit is 32 KiB.

## Install a skill

Create a folder such as `team-review` under `OURO_HOME/skills` for personal use or `.ouro/skills` in the workspace for project use. Put a `SKILL.md` file directly inside it. Give the file a YAML header and instructions.

```markdown
---
name: review
description: Check a proposed change for missing tests.
---

Identify the observable behavior and list any untested failure cases.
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

## Select a skill

Press `Ctrl+S` to manage packages. Open Skill sources from Actions to control OURO, Agents, Codex, and Claude discovery at user or project scope. `ouro config skills --json` shows the current roots. Disabling a plugin skill leaves its tools available.

Type `@skill` followed by a space at the start of the composer. Use the arrow keys to move, `Space` to select several items, `Enter` to add them, or `Esc` to cancel. Verify the source when names repeat.

The next model request sees the current catalog. Explicit selections load the instructions at submission. An unavailable package leaves the draft editable. Accepted input retains its instructions across queuing and retries. Editing and resubmitting reads the current files.

## Limit tool access

Skills use the session's tool permissions. Choose the detected shell name, typically PowerShell on Windows or Bash on POSIX. These examples change settings in a separate home.

```bash
ouro config permissions --home ./.ouro-dev --tool PowerShell --mode approval
ouro config permissions --home ./.ouro-dev --tool Write --mode deny
ouro config permissions --home ./.ouro-dev --plugin dev.example.plugin --mode approval
ouro config tool-execution --home ./.ouro-dev --mode parallel --max-concurrency 4 --max-output-chars 100000
ouro config queued-inputs --home ./.ouro-dev --consumption-mode all-at-once
ouro config run-budget --home ./.ouro-dev --max-model-rounds 50
ouro config skills --home ./.ouro-dev --disable-domain codex --disable-granularity project
```

# Command-line and terminal hosts

Run `ouro` to open the full-screen terminal or `ouro run --print "hello"` to submit one request. Use `ouro <group> --help` to inspect an installed command group.

## Command scope

Top-level `--approval-mode` (`ask`, `review`, `full_auto`), `--unattended`/`--no-unattended` and `--afk` set terminal defaults for new sessions. A remembered welcome draft retains its choices. Opening an existing session with `ouro --session <id>` keeps that session's saved settings, even if you supply startup defaults.

With `ouro run`, put these options after `run`. The command saves explicitly selected settings on the new session or updates the `run --session <id>` target before submitting input. Omitted settings on an existing session stay unchanged. In both forms, the [AFK preset](automation.md#unattended-execution) selects `full_auto` and enables unattended operation. It cannot be combined with either individual setting.

The terminal keeps a single window selection. Its session revision invalidates late history, status and navigation reads. A child view keeps the parent as the control session and allows browsing only. The input queue, pending interaction and transcript live in window state. Widgets render those values. The command catalog binds execution, completion, menu placement and session capabilities. An open navigation subscription follows side conversation membership and status alongside agent updates.

The selected home identifies a shared local engine. Protocol v9 sends usage corrections and resets to the running engine through `POST /v1/usage/modify` and `POST /v1/usage/reset`. The CLI reserves offline access for local writes when no engine is running. Accepting new input or changing session settings immediately unarchives the conversation. Conversation history responses include the page, runs and compactions, and resource queries honor the requested IDs. The engine returns the updated skill directly when its enabled state changes. It carries plugin-defined review actions, independent input and run actions, and command notices. It includes the main conversation status and side conversations in navigation snapshots. It carries structured message metadata, run checkpoints and public tool waits. If an older engine is still running, close its windows and let it stop before reconnecting. The launcher clears stale `engine.error` files before startup and consumes the diagnostic on failure. Runtime validation errors omit input values. The host redacts common credential assignments before writing the diagnostic. A configuration error during engine startup returns exit code 2. Short storage operations can run locally. The terminal uses `ConfigGateway` for static configuration, account management, and offline transfer. `SessionGateway` connects to the engine for sessions, plugins, tasks, MCP, and usage.

- `run`, `approve`, `reject`, and `abort` control work.
- `session`, `resource`, and `agent` manage conversations, files, and delegation.
- `provider`, `config`, and `skills` manage model routes, policies, and instructions.
- `plugin` and `mcp` manage extensions and tool servers.
- `usage` queries the ledger. `data` imports and exports archives.

With `run --session <id>`, repeat `--session-ref <related_id>` to attach several [session references](model-input.md#session-references). In a side conversation, `--session-ref main` selects the owning main conversation. Both follow-ups and `--queue-mode steer` keep references separate from the prompt. You can omit the prompt when supplying `--session-ref`, `--resource` or `--skill`.

Use `ouro run --skill review --skill style "Check the patch"` to activate multiple [skills](extensions.md#explicit-references). Each name must identify one enabled package in the target workspace. An unknown, disabled or ambiguous selection fails before the input enters the queue.

The CLI sends session metadata changes, imports and resource removals to the local engine. Open conversation windows receive updated snapshots. Plugin inventory and MCP configuration edits can use local files while the engine is offline. A shared lease prevents startup during those operations.

## Results

Command groups using `--json` return a JSON object with a top-level `status` (`"ok"` on success, `"failed"` with `error` and `error_type` on failure; plugin lifecycle records are nested under `plugin` / `plugins` so domain state does not collide with the command envelope). `run` displays reasoning and answers as text by default. `--json` returns a single object with `session_id`, `run_id`, `status`, `approval_mode`, `unattended`, `final_text`, `usage`, `had_tool_error`, error details, and startup diagnostics. `had_tool_error` reports any recorded tool error observation in the run, including legacy observations. The run can still complete successfully. A later unrelated failure returns 1. Only a tool pipeline failure that directly terminates the run sets the host-reserved `checkpoint.error_code=tool_execution_failed`. Continuation clears the old termination cause. Argument parsing can fail before JSON output begins. Check the exit code and standard error.

| Exit code | Meaning |
|---|---|
| 0 | Command completed |
| 1 | General error or failed run |
| 2 | Invalid arguments or configuration |
| 3 | Credential or connection check failed |
| 4 | Waiting for approval, user input, or a child result, or paused |
| 5 | Run aborted |
| 6 | Run failed directly because of a tool pipeline failure |
| 7 | Persistence error |

## Interaction identity

The server includes `wait_id` in pending approval and question views. CLI, terminal windows and clients answering on behalf of a child return the observed ID unchanged. Stale or missing IDs conflict with an identified wait. Refreshing the interaction obtains the current decision. A legacy pending wait can have a null ID.

Engine protocol 10 accepts `{"approved": true, "for_session": true}` or `{"approved": false, "reason": "Use the staging folder"}` in the `answer` field of the existing interaction resolution endpoint. Omitting `for_session` keeps approval local to the call. Session snapshots expose `tool_grants`. Send the exact `binding.identity` as `{"identity": "..."}` to `POST /v1/sessions/{id}/approvals/revoke` to remove a grant. Blank identities are invalid. The response reports `{"revoked": true}` when a grant was removed and `{"revoked": false}` when it was absent. A removal notifies other windows.

## Programmatic tool calling (PTC)

Install the optional `ouro-agent[ptc]` extra in the environment running OURO. Source checkouts can use `uv sync --extra ptc` and `uv run --extra ptc ouro`. The qualification matrix covered Python 3.14 on Windows x64, Linux x86_64 with pidfd support, and macOS arm64 and x86_64. PTC requires `pydantic-monty` (with its worker binary) and `psutil`. The host checks these dependencies when enabling PTC, preparing a default model request with PTC enabled and starting or rebuilding a program. An unavailable worker raises a configuration error. The engine and settings UI can still open so the user can disable PTC. Disabled installations can run without these packages.

```sh
ouro config tool-execution --ptc on
ouro config tool-execution --ptc-tool plan:ExitPlanMode=ptc --ptc-tool ouro.host/tools/Read=native
ouro config tool-execution --ptc-tool plan:ExitPlanMode=inherit
ouro config tool-execution --json
ouro config tool-execution --ptc off
```

`tool_execution.ptc.enabled` defaults to false. Each `--ptc-tool` changes one key in the sparse boolean map `tool_execution.ptc.tools`. Use the registered identity, such as `ouro.host/tools/Read`, `<owner>:<name>`, or the registered MCP identity containing the stable server ID and remote name. The values `ptc`, `native` and `inherit` set true, set false and remove the key. Offline preferences survive updates. An empty disabled section may be omitted. Changes affect the next decision. An already admitted program keeps its original directory and still requires a qualified runtime to resume.

Under **Tool → Execution**, switch **Execution mode** between `native` and `ptc`. In PTC mode, **PTC ROUTING** shows each tool's effective mode and saved routes for offline tools. Select a tool to choose `default`, `ptc` or `native`. The `default` option shows the tool's declared mode when available and clears the override when selected. Changes save immediately. Switching to `native` preserves saved routes.

Under **Tool → Approval**, configure the `review` mode approval reviewer and timeout, per-tool policy overrides across built-in, plugin, and MCP tools, and group-level policies for plugins and MCP servers (`default`, `allow`, `ask`, `deny`). Plugin default policies are also available under **Manage plugins**, and MCP server trust/effect settings (`--trust-annotations`, `--tool-effect`) are managed in the MCP menu or via `ouro mcp set`. A `deny` setting applies in every approval mode, including when a tool has an explicit `allow` under a denied plugin or server. Offline rows show the saved tool override.

```sh
ouro config permissions --tool Write --policy allow
ouro config permissions --plugin my-plugin --policy deny
ouro config permissions --reviewer builtin.rules --reviewer-timeout 10
ouro mcp set "Docs" --policy ask --tool-policy search=allow --trust-annotations
```

## Managed accounts

Use `provider auth methods` to discover login methods. The `login`, `status`, and `logout` actions operate on a provider instance. `list` and `forget` operate on saved credentials. A static API key uses the provider's configured credential reference.

Open Manage providers in Actions, choose an instance, then select Authentication. Browser login shows progress and supports cancellation. Success refreshes the account binding. Failure reports a diagnosis without exposing keys, tokens, or callback parameters.

## Terminal interface

The startup frame appears before Textual loads. The application mounts the workspace and gives focus to the composer. Each window has independent navigation, drafts, and display state. Windows sharing a home observe the same engine.

### Saving settings

Press `Enter` to switch a setting **On** or **Off**. For a list of options, the current value is marked. Press `Enter` to choose a value or `Esc` to go back without changing it. Standalone choices such as **Session grouping** and **Queued messages** return to the previous menu after saving.

In **Tool**, turn on **Run together** to let eligible tools run at the same time. **Max at once** limits how many can run together. **Output limit** caps the number of characters in each tool result. Choose **Save** to apply the two limits.

Standalone switches save immediately, even on pages with a Save action. The engine uses **Run together** and **Max at once** when it forms the next tool group. It checks **Queued messages** the next time it takes messages from the queue, including messages already waiting. Changes to subagent permissions and subagent definition approval/unattended settings (`ouro agent definition create/update --approval-mode {inherit,ask,review,full_auto}` and `--unattended` / `--no-unattended` / `--inherit-unattended`) apply only when creating new subagent sessions.

Create and edit forms show **Unsaved** in the title while changes are pending. Choose Save to submit the form or Apply for plugin settings. Limits, thresholds and the allowed model list also use Save. Leaving a form with `Esc` discards only pending changes.

### Keyboard shortcuts

During tool approval, the choices and bottom input stay visible. Press `Tab` or click the input to type a denial reason. `Enter` denies only the current call if the reason contains text. `Esc` or `Tab` discards the reason and returns to the selected choice. The reason stays separate from conversation drafts, commands and input history. `Alt+Up` / `Alt+Down` and `PageUp` / `PageDown` still scroll the tool arguments while you type.

Question forms show only the supplied options. Press `Tab` or click the input for a custom reply. `Enter` accepts nonblank text as the single answer or appends it to checked choices for a multi-select field. `Esc` or `Tab` discards the temporary reply and keeps the cursor and checked choices. Fields without options focus the input directly and keep it focused on `Esc` and `Tab`. Use `Left` and `Right` on the choices or in an empty text-only field to revisit answers. The final field submits the form. Failed submissions retain the text for retry. Each new question starts at the top. You can page through the question while choosing options or typing a reply, including in text-only fields.

While typing review feedback, press `Esc` to discard the draft reply and return to the choices. Manual compaction keeps the composer disabled in the conversation being summarized. Switching conversations leaves the new conversation’s input and focus independent.

The focused control handles local actions first. `Enter` confirms a menu choice or an inline field. `Esc` returns to the parent menu or cancels an edit.

| Key | Action |
|---|---|
| `Enter` | Submit or queue input |
| `Ctrl+Enter` | Insert a newline in a multiline field |
| `Ctrl+G` | Steer the active run |
| `Ctrl+N` | Start a session |
| `Ctrl+O` | Select a session |
| `Ctrl+P` | Open Actions |
| `Ctrl+S` | Manage skills |
| `Ctrl+T` | Manage tasks |
| `Alt+P` | Manage plugins |
| `Alt+T` | Cycle reasoning settings |
| `Alt+A` | Cycle safe approval modes (`ask` ↔ `review`) |
| `Alt+Home`, `Alt+End` | Jump to the top or bottom |
| `Alt+Up`, `Alt+Down` | Page through questions or tool arguments, otherwise move between user messages |
| `PageUp`, `PageDown` | Page through questions or tool arguments, including while typing a reply |
| `Alt+Left`, `Alt+Right` | Navigate side conversations, the return node, and child agents |
| `Ctrl+C` | Copy a selection or abort the active run |
| `F1` | Open help |
| `Ctrl+Q` | Close this window |

### Commands

Type a slash at the start of the composer for completion. Built-in names take precedence. Use the owner-qualified name to disambiguate a plugin command.

- `/new` starts a session. `/workspace` selects a directory for a new session. Use `/workspace clear` to clear recent directories.
- `/sessions` or `/resume` opens the session list. `/navigate` moves within the conversation.
- `/fork` or `/branch` copies history. Select `full` or a message such as `#3`. `/btw` opens a side conversation.
- `/model <provider/endpoint>` selects a route. `/thinking` or `/reasoning` sets reasoning preferences. `/thoughts expand` and `/thoughts collapse` affect display only.
- Open `/approval` or click the approval indicator to select `ask`, `review` or `auto` (`full_auto`). Tab toggles unattended operation immediately. You can also type `/approval away on` or `/approval away off`. The status line shows `/away` when unattended operation is enabled.
- When session grants exist, the approval menu also shows **Revoke** actions. Use `/approval revoke <identity>` to remove one grant. After `revoke`, type a space and a tool name or identity prefix to filter the list. Select a match and press `Enter`.
- `/approval auto/away` applies the same settings as `ouro session afk <id> on`. The CLI command `ouro session afk <id> off` resets both settings to interactive `ask`. Queued approval commands are cancelled if you switch conversations before execution. Changes leave pending requests intact.
- `/context` shows the latest ordinary model request and completed reply for the visible session or a supplied session ID. `/compact` requests compaction. `/summary` displays the latest summary.
- `/unqueue` recovers pending input. `/edit #N` loads a user message. Submission replaces that message and the history after it.
- `/continue` resumes eligible work. `/abort` requests cancellation. `/export` saves the current conversation and attachments.
- `/actions` or `/menu` opens Actions. `/help` shows commands and shortcuts. `/quit` or `/exit` closes the window.

### Input and navigation

Start a draft with `@file`, `@skill` or `@session` to select references. Each selection retains its identity separately from text. Ordinary input queues behind active work. Each writable session retains its own draft when switching nodes.

Side conversations appear to the left of the main session and hide inherited messages. Child agents appear to the right. The window observes the visible conversation and the root agent tree independently. Delayed navigation results apply only to the current target.

Approval panels show the proposed call. Questions collect answers by field. Reviews display the actions and prompts supplied by the plugin. If another window resolves an interaction, the updated engine state takes precedence. Closing a menu or window leaves accepted work running.

### Preferences and recovery

`config/tui.json` stores colors, welcome style, reasoning and trace visibility, session grouping, three recent actions, and up to twenty workspaces. Preference writes are serialized. The latest theme selection wins. Drafts are stored separately. Turning draft memory off removes saved drafts.

The base welcome style is Still. An unavailable extension falls back to the base page while retaining the saved ID. Style changes preserve composer identity and focus. Status text distinguishes work in progress, success, warnings, risky actions, and failures independently of color.

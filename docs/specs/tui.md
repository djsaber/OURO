# Terminal interface

Run `ouro` without a subcommand to open the terminal. The startup frame appears before Textual loads. The application mounts the workspace and gives focus to the composer. Each window has independent navigation, drafts, and display state. Windows sharing a home observe the same engine.

## Keyboard shortcuts

The focused control handles local actions first. `Enter` confirms a menu choice or saves an inline field. `Esc` returns to the parent menu or cancels an edit.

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
| `Alt+A` | Cycle approval settings |
| `Alt+Home`, `Alt+End` | Jump to the top or bottom |
| `Alt+Up`, `Alt+Down` | Move between user messages or past the last one to the bottom |
| `Alt+Left`, `Alt+Right` | Navigate side conversations, the return node, and child agents |
| `Ctrl+C` | Copy a selection or abort the active run |
| `F1` | Open help |
| `Ctrl+Q` | Close this window |

## Commands

Type a slash at the start of the composer for completion. Built-in names take precedence. Use the owner-qualified name to disambiguate a plugin command.

- `/new` starts a session. `/workspace` selects a directory for a new session. Use `/workspace clear` to clear recent directories.
- `/sessions` or `/resume` opens the session list. `/navigate` moves within the conversation.
- `/fork` or `/branch` copies history. Select `full` or a message such as `#3`. `/btw` opens a side conversation.
- `/model <provider/endpoint>` selects a route. `/thinking` or `/reasoning` sets reasoning preferences. `/thoughts expand` and `/thoughts collapse` affect display only.
- `/approval` selects `inherit`, `auto`, `approval`, `deny`, or the unattended preset `afk`.
- `/context` shows the latest ordinary model request and completed reply for the visible session or a supplied session ID. `/compact` requests compaction. `/summary` displays the latest summary.
- `/unqueue` recovers pending input. `/edit #N` loads a user message. Submission replaces that message and the history after it.
- `/continue` resumes eligible work. `/abort` requests cancellation. `/export` saves the current conversation and attachments.
- `/actions` or `/menu` opens Actions. `/help` shows commands and shortcuts. `/quit` or `/exit` closes the window.

## Input and navigation

Start a draft with `@file` or `@skill` to select references. Each selection retains its identity separately from text. Ordinary input queues behind active work. Each writable session retains its own draft when switching nodes.

Side conversations appear to the left of the main session and hide inherited messages. Child agents appear to the right. The window observes the visible conversation and the root agent tree independently. Delayed navigation results apply only to the current target.

Approval panels show the proposed call. Questions and plan reviews collect answers through their own controls. If another window resolves an interaction, the updated engine state takes precedence. Closing a menu or window leaves accepted work running.

## Preferences and recovery

`config/tui.json` stores colors, welcome style, reasoning and trace visibility, session grouping, three recent actions, and up to twenty workspaces. Preference writes are serialized. The latest theme selection wins. Drafts are stored separately. Turning draft memory off removes saved drafts.

The base welcome style is Still. An unavailable extension falls back to the base page while retaining the saved ID. Style changes preserve composer identity and focus. Status text distinguishes work in progress, success, warnings, risky actions, and failures independently of color.

The Tool settings menu has a Programmatic tool calling toggle. When enabled, PTC ROUTING lists visible tools and saved offline entries. Cycle a route among Inherit, PTC and Native. Inherit displays the tool's default when available. Save writes only changed overrides by registration identity and preserves permission settings. Disabling the toggle preserves the saved routes.

## Provider authentication

Open Manage providers in Actions, choose an instance, then select Authentication. Browser login shows progress and supports cancellation. Success refreshes the account binding. Failure reports a diagnosis without exposing keys, tokens, or callback parameters.

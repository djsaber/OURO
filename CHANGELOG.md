# Changelog

Releases appear newest first. Commands, storage formats, and compatibility notes apply to the version shown.

## 0.5.4 — 2027-01-01

- Tool approval prompts now display full, scrollable parameters so you can review what a tool will do before deciding. You can approve a single request, deny it with a brief reason to guide the next step, or allow that tool for the rest of the current conversation without changing your global approval settings.
- Open `/approval` at any time to review and revoke tools allowed for the current conversation.
- Question menus now show only the offered choices; press `Tab` or click the reply box to type a custom answer or add a note alongside checked options, and press `Esc` or `Tab` to return to the choices without affecting your conversation draft.
- Long approval details and multi-step questions now support consistent scrolling while reading or typing, start each new question from the top, and let you move back and forth to revise earlier answers before submitting.

## 0.5.3 — 2027-01-01

- Side conversations now work as full conversations with live status and title updates in the navigation bar, and you can reference related conversations directly with `@session`. OURO can also list and read related conversations on demand within your delegation and approval boundaries.
- Skills, attachments, session updates, and usage adjustments now stay consistent between the terminal and command line and refresh open windows right away. Sending a new message or updating settings on an archived conversation reopens it automatically.
- Interaction panels keep your reading position steady when closing, and pressing `Esc` while typing review feedback or an "Other" answer returns cleanly to the choices. Switching conversations while browsing subagents, summarizing history, or starting commands preserves your selection, permissions, and live updates.
- Context inspection reflects the skills and attachments actually sent to the model, and media inputs and conversation summaries adapt to the selected model's capabilities.
- Review prompts now show custom titles, actions, options, and feedback prompts, and interrupting a waiting or queued subagent delivers its result right away. Reconnecting external tools or editing agent profiles no longer disrupts active plugins, and faulty tool refreshes or conflicting mode requests are handled without interrupting your conversation.

## 0.5.2 — 2026-12-29

- Choose how OURO handles tool requests in each conversation. It can ask you, consult a reviewer, or proceed automatically. You can still allow, block, or require confirmation for individual tools and groups.
- Turn on unattended operation without changing your approval rules. OURO declines new requests that need your confirmation and leaves pending requests for you to answer later.
- File approvals now apply only to the file you reviewed. If the destination changes while OURO waits, the original approval no longer applies.
- Scheduled tasks start a new conversation when you change their working folder, keeping each project's history separate.
- **Before upgrading**, keep your existing OURO home and use a new folder for 0.5.2. Earlier conversations and session exports cannot be opened in this version. Use the previous version to access them.

## 0.5.1 — 2026-12-21

- Added GPT-6.3 Astra to the OpenAI and Codex model presets.
- Made the terminal start faster and simplified menu labels and navigation.
- Separated tool execution and approval settings. You can now see how each tool will run and change its approval rules independently.
- Standalone switches now save immediately. Forms mark unsaved edits, and leaving with Esc keeps the switches you already changed.
- Added a code preview and line count alongside the elapsed time for `RunCode` calls.
- You can now use `/edit` to revise a scheduled prompt in the current conversation without changing the schedule or the original run record.

## 0.5.0 — 2026-12-17

- Added optional programmatic tool calling. OURO can search across files, filter matches, and return just the relevant passages in one step. Choose which tools can work together in Tool settings.
- Made long conversations faster to open and smoother to scroll while replies arrive. Tool arguments stay on one line as you resize the terminal.
- Kept edits tied to the selected message when switching between sessions with similar histories.
- Preserved original attachment names when exporting and importing sessions. Files with the same name remain separate.
- Improved progress updates when child agents start or resume work. Retrying an interrupted task now delivers the result to the parent conversation more reliably.
- Update the optional welcome themes to 0.5.0 to keep using Horizon, Quantum veil, and Matrix.

## 0.4.12 — 2026-12-10

- Added `/context` to inspect the last model request, read its full reply, and copy the preview. The context indicator now shows the request's cache hit rate.
- Allowed `/btw` to open a side conversation before the first question. Alt+Left and Alt+Right switch sessions. Alt+Up and Alt+Down navigate messages or scroll through an approval.
- Restored the selected message number, text, attachments, and skill references when editing history.
- Added independent controls for user and project skill sources. Packages with the same display name can be managed by folder and source. New packages appear on the next selection or request.
- Added a provider reset action that preserves credentials. Improved draft, reasoning, and tool result retention across compaction, session changes, and resumed work.
- Third-party plugins require a release compatible with this version.

## 0.4.11 — 2026-11-24

- Added `/btw` for side conversations that inherit context and support follow-up questions and tools.
- Added numbered message selection to `/edit`. Resubmission starts from the selected message with its attachments and skills.
- Clarified menu results, when settings take effect, and how to recover from login, plugin, and attachment errors. Improved draft restoration.
- Honored proxy bypass settings and allowed retries on a different connection route after network failures or stalled responses.
- Added the UI Workbench example for prototype comparison and viewport inspection. User plugins require compatible releases.

## 0.4.10 — 2026-11-21

- Updated model defaults and capabilities, including GPT-6.2, Gemini 4, and Qwen4 Max.
- Added clickable session origins to delegated results and parent instructions.
- Improved context, attachment, reasoning, and child result continuity across model changes and compaction.
- Preserved reading position during history browsing and session changes. Improved input responsiveness and progress display.
- Grouped tool permissions and execution settings by built-in tools, external tools, and plugins. Simplified skill, prompt, and data menus.

## 0.4.9 — 2026-11-16

- Reduced startup time and updated model, tool, and task status more promptly.
- Preserved menu position on return. Ctrl+A now toggles the filtered selection without changing selections outside the filter.
- Grouped skills by source and exposed descriptions and paths. Plugin details now include icons, authors, and installed versions where available.
- Allowed steering and follow-up messages to include skills, attachments, and file references. Custom homes retain access to third-party user skills.
- Improved compatibility with earlier messages when switching models.

## 0.4.8 — 2026-11-11

- Preserved reasoning across provider and model changes. Custom connections can configure how prior reasoning is sent.
- Updated built-in model presets, capabilities, defaults, and OpenCode Go options.
- Added the version to startup feedback and simplified borders around input, commands, and pending messages.
- Centralized delegation in the main session and limited child agents to one level.

## 0.4.7 — 2026-11-08

- Added immediate startup feedback and allowed typing while external tools connect in the background.
- Grouped welcome styles by package with descriptions, authors, and persistent filtering. Added Quantum veil, redesigned Horizon, and grouped colors by family.
- Updated session controls as state changes and added navigation by child execution.
- Accelerated file and content search, added directory exclusions, and displayed search conditions.
- Applied the same approval rules to paths outside the workspace. Relative paths still resolve from the session workspace.
- Removed `/clear` and the Tide and Iris welcome styles.

## 0.4.6 — 2026-11-06

- Applied changes to compaction, permissions, queue handling, and budgets to subsequent operations without interrupting active work.
- Retained reasoning more reliably during compaction and continuation.
- Reduced repeated goal instructions while preserving objective and progress changes across retries, recovery, and compaction.

## 0.4.5 — 2026-11-04

- Draft memory now restores model, reasoning, and approval choices even before the first message.
- Improved submission order and dispatch of pending requests after a run ends.
- Reduced pauses during continuous typing.

## 0.4.4 — 2026-11-03

- Improved terminal colors and gradients in Windows Terminal, VS Code, and WSL.

## 0.4.3 — 2026-11-03

- Allowed recovery from invalid tool arguments, including after a pause or restart.
- Added bulk session archiving and restoration. Cancelling preserves the filter and selection.
- Grouped provider and model settings into basic and advanced options. Clarified reasoning controls and status.
- Consolidated plugin actions and capability summaries. Simplified help and improved menu loading.

## 0.4.2 — 2026-11-02

- Unified the display of uploads, paths, and skills across drafts, conversations, and queued messages. Preserved their positions during editing and undo.
- Simplified child agent management and added individual enablement controls. Updated task handoff and result presentation.
- Grouped reasoning, auxiliary messages, and execution visibility settings. Made draft memory and other switches directly editable.
- Improved session title updates, focus, alignment, and layout at different widths.
- Accelerated file and text searches in large directories.

## 0.4.1 — 2026-10-30

- Reduced missing and duplicate messages across terminals, reopened sessions, and resumed tasks.
- Fixed stalled response display after closing a menu or changing pages.
- Kept tool duration consistent before and after completion.
- Improved continuity between reasoning, answers, and tool calls in consecutive replies.

## 0.4.0 — 2026-10-29

- Accelerated long-history loading, scrolling, resizing, and trace expansion. Preserved the reading position on return.
- Improved persistence of conversations, attachments, and tool results across cancellation, retry, restart, and recovery.
- Managed older image, audio, and video inputs within context limits while retaining current work and file references.
- Improved child progress, result delivery, and task continuation. Reduced duplicate execution.
- User plugins must declare support for the 0.4 series or later. Theme package 0.3.6.post2 added compatibility. Core and theme releases can use independent versions.

## 0.3.8 — 2026-10-22

- Applied skill installation, updates, removal, imports, and enablement changes on subsequent use without restarting.
- Explicit skill references load the current document. Accepted queued input retains its submitted instructions.
- Added automatic context compaction during long tasks. Preserved skills and outstanding tools across recovery.
- Reduced repeated context in Plan, Goal, and delegation. Forks no longer inherit active goals.
- Expanded the request preview to show the context sent after compaction.

## 0.3.7 — 2026-10-22

- Matched menu backgrounds to the active palette and removed side borders.
- Improved title and selection contrast across previews and nested menus.
- Improved compatibility between independent theme and core updates.

## 0.3.6 — 2026-10-21

- Improved animation smoothness and preserved the selected style when optional dependencies were unavailable.
- Aligned session titles, messages, input, and status. Improved wrapping around tool calls and kept the workspace visible.
- Preserved text colors and emphasis during selection. Matched the context gauge to the active palette.
- Fixed incomplete parent menus after returning from a submenu.

## 0.3.5 — 2026-10-21

- Added collapsible execution traces. Completed tasks keep the final answer and related reasoning visible by default.
- Added a display option for auxiliary messages and improved command output copying.
- Refined terminal colors, message hierarchy, animation loading, and resize behavior.
- Fixed stale queued input after sending, withdrawing, or switching sessions.
- Added DeepSeek Search and Tavily Search examples for web search, extraction, and site exploration.

## 0.3.4 — 2026-10-19

- Kept tasks running across page changes and synchronized progress across terminals.
- Opened long conversations at the latest messages and loaded older history on upward scroll.
- Reduced flicker, input movement, and focus loss during navigation and submission.
- Improved display of streamed text, reasoning, and tool results after session changes and recovery.
- Reduced delays from history loading and background updates.

## 0.3.3 — 2026-10-18

- Improved reasoning retention across turns and tool calls and simplified the available controls.
- Made the output limit optional and added an independent summary budget.
- Corrected context usage and remaining capacity displays.
- Preserved menu filters during navigation and added Tab focus cycling.
- User plugins require an update to the plugin interface shipped with this release.

## 0.3.2 — 2026-10-17

- Revised keyboard shortcuts for submission, multiline input, navigation, editing, selection, and copying.
- Refined model instructions for combining tool calls and assessing risk from evidence.

## 0.3.1 — 2026-10-17

- Separated reasoning effort and summary preferences. Improved reasoning retention across tool calls.
- Converted long pastes into attachments and unified file and skill reference display.
- Improved draft recovery across restarts, navigation, undo, and editing. Preparing attachments no longer creates empty sessions.
- Prevented background updates from taking input focus.
- Restored history visibility during tool execution and cleared animation and argument previews on failure.
- Clarified tool descriptions and input errors.

## 0.3.0 — 2026-10-15

- Added OpenCode Go presets for multiple protocols and common models.
- Added goal creation by command, pause, resume, replacement, and budget adjustment. Paused goals still allow ordinary conversation and tool use.
- Reduced duplicate execution and retained completed tool results across pauses and recovery.
- Updated session controls and task status more promptly. Improved response timing and reduced delays before tools start.
- Allowed to-do lists alongside other calls. Each update supplies the full list, including an empty list to clear it. Prior lists remain in history.
- Use `/goal cancel` to cancel a goal. User plugins must declare support for the 0.3 series.

## 0.2.4 — 2026-10-14

- Included the full terminal and Still welcome page in the base package. Made additional styles available through `ouro-agent[themes]`.
- Listed styles available in the current environment and retained preferences through temporary dependency failures.
- Added Linux installation guidance for dot-matrix dependencies.
- Fixed layout during data upgrades and failure recovery on startup and resize.
- Fixed a pipe leak when plugins exited after sending invalid or oversized messages.

## 0.2.3 — 2026-10-14

- Accelerated command, file, and skill menus with many candidates. Improved welcome backgrounds and menu placement.
- Preserved original input, attachments, and skills during forks, undo, and editing.
- Added plugin configuration editing, validation, import, export, and an example package.
- Added inline credential editing for plugin keys and environment references. Tab changes the binding type.
- Simplified plugin management, removal prompts, and long content previews.
- Left unconfigured credentials blank. Provider presets no longer bind environment variables automatically.

## 0.2.2 — 2026-10-13

- Added multi-selection through `@file` and `@skill` with editing, undo, and draft recovery.
- Extended upgrades to older session context and provider settings. Improved progress reporting and performance for large histories.
- Isolated failures by item. Confirmed cleanup affects only failed items and preserves successful upgrades.
- Improved interruption recovery and removed the terminal fallback that erased all user data.
- Restored missing cache write counts for Responses models.

## 0.2.1 — 2026-10-12

- Introduced `ouro-upgrade` to inspect, back up, and upgrade supported data in a selected home, with interruption recovery.
- Added automatic terminal upgrades on version mismatch and progress feedback during startup.
- Added recovery options after a failed upgrade. Destructive initialization displays its scope and defaults to cancellation.
- Prevented concurrent maintenance and application writes.
- Added upgrade documentation and consolidated development guidance.

## 0.2.0 — 2026-10-12

- Introduced plugin SDK v3 with custom agent loops, providers, cooperating services, code execution, and scheduling.
- Improved plugin activation, upgrades, removal, capability composition, and recovery of active work.
- Reduced repeated initialization and resource use from inactive capabilities.
- Stabilized history display, session switching, and consecutive approvals.
- Added plugin examples and development guidance.
- Adopted the MIT License and included it in source and distributions.
- Expanded the public README with a terminal preview, installation, model selection, data locations, and upgrade instructions.

## 0.1.0 — Early development

- Introduced the local agent, CLI, terminal interface, multiple providers, sessions, tools, and approvals.
- Added plugins, skills, MCP, child agents, Goal, Plan, and scheduled tasks.
- Supported file and SQLite storage, session recovery, data transfer, and multimodal attachments.
- Improved terminal interaction, media handling, resource access, and concurrent storage.
- Added architecture records, user guides, specifications, and developer documentation.

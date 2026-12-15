# Source map

Find the operation you want to change, then follow its entry point to the module that owns the rule or external interaction.

| Operation | Source entry | Rule or external boundary |
|---|---|---|
| Resolve the local home | [Local primitives](../../ouro/local/) | `resolve_home` selects the home path. File access, permissions, locks and subprocesses have separate modules. |
| Parse and run a command | [Command modules](../../ouro/cli/commands/) | Each domain owns its arguments and handlers. The provider grammar lives in [provider_parser.py](../../ouro/cli/commands/provider_parser.py). |
| Format CLI output | [CLI I/O](../../ouro/cli/io.py) | Commands share JSON encoding, diagnostics and exit codes. |
| Accept input | `ouro/app/sessions/` | The ledger commits the input receipt, resource ownership and queue position. |
| Admit files | `ouro/app/sessions/attachments.py` | The receipt identifies uploads by resource ID. Request preparation resolves the current path and bytes for the requesting session. |
| Publish resources | `ouro/adapters/sqlite/resources.py` | Uploads, tool observations and branch copies publish independent files with the owning rows. |
| Transfer session trees | `ouro/adapters/sqlite/archive.py` | ZIP entries carry the selected files, their transfer sizes and SHA-256 digests. |
| Schedule and drive a turn | [Execution engine](../../ouro/app/execution/engine.py) | `SessionScheduler` queues eligible sessions. `RunAttempt` supplies the session scope and capabilities to the turn pipeline. |
| Prepare model input | `ouro/app/context/` | The prepared request consists of atomic message frames, the selected tools, the system prefix and the request header. |
| Group calls | `ouro/kernel/submission.py` | Admission freezes target bindings and batch boundaries. The turn pipeline checks limits and advances the submission cursor. |
| Execute tools | `ouro/app/execution/tools.py` | Each attempt checks current permission before execution. Recovery reads earlier committed calls through `ToolHistoryPort`. |
| Settle a batch | `ouro/app/execution/settlement.py` | Prepare hooks, mode updates and ordered receipts for the batch transaction. |
| Close a model exchange | `ouro/kernel/message.py` and `ouro/kernel/submission.py` | The kernel matches receipts and selects missing results. The SQLite ledger commits them with termination or input takeover. |
| Change a session mode | `ouro/app/extensions/` | Release decisions cover the owning activation, pending inputs and suspended calls. |
| Control delegated agents | `ouro/app/agents/` | The parent authority and budget constrain child sessions. |
| Schedule a task | `ouro/app/tasks/` | Each claimed occurrence owns one execution and session input. Time and settlement rules live in `ouro/kernel/`. |
| Expose capabilities | `ouro/adapters/plugins/host.py` | The host takes a capability snapshot for each attempt. The SDK is independent of host implementation types. |
| Query live views | `ouro/app/engine.py` | `observe` projects snapshots, histories, interactions and run state. The server serializes each event as an SSE frame. |
| Attach a window | `ouro/server/client.py` | Endpoint discovery and local authentication precede the snapshot-first subscription. |
| Recycle a tree | `OuroEngine.trash_tree` | The engine stops members in scope. SQLite compares the confirmed member identities within the transaction that publishes the recovery record. |

The composition root wires concrete storage, provider, tool and extension implementations. Domain code uses the standard library. Application use cases depend on inner contracts. The SQLite adapter maps those contracts to indexed columns, transactions and resource files. Architecture tests check source dependencies, cycles and interface sizes. [Architecture tests](../../tests/architecture/)

The normalized database identifies its layout with SQLite application ID and user version 8. The writer upgrades version 7 transactionally. Session archive manifests use version 2 and readers also accept version 1. The database adapter opens its own layout and creates a fresh database for a new home.

## Terminal host

[entry.py](../../ouro/tui/entry.py) prepares the terminal before loading the Textual application. The six domains under [ouro/tui](../../ouro/tui/) separate the launch path, window operations and reusable controls.

| Domain | Responsibility and dependency direction |
|---|---|
| [runtime](../../ouro/tui/runtime/) | `HostClient` owns window selection and the lifetime of its client. `SessionGateway` sends engine requests. `ConfigGateway` handles static local configuration, accounts and offline transfer. Stream decoding, projections and `WindowState` are independent of Textual. |
| [terminal](../../ouro/tui/terminal/) | Startup, drivers, clipboard, Strip composition, wrapping, presentation, theme tokens and TCSS. Startup postpones framework imports until terminal handoff. |
| [ui](../../ouro/tui/ui/) | Generic choice lists, editors, forms and widgets. Only the standard library, Textual, Rich and terminal primitives are available here. |
| [workspace](../../ouro/tui/workspace/) | [`Workspace`](../../ouro/tui/workspace/assembly.py) connects the flows for a [window](../../ouro/tui/workspace/window.py). Session and history flows install observations and page the transcript. Input and completion handle drafts, files and commands. The composer, conversation, interaction panels and welcome pages communicate through messages and narrow callbacks. |
| [workflows](../../ouro/tui/workflows/) | Menus and configuration flows use `WorkflowContext` and generic UI primitives. They access window operations through the contracts defined by their callers' needs. |
| [app.py](../../ouro/tui/app.py) | `OuroTuiApp` binds keys, composes widgets, manages mount and shutdown, and routes Textual events to the workspace. |

The optional [theme package](../../packages/tui-themes/) uses the `WelcomeStyle`, `WelcomePage`, and `ThemePackage` contracts. The [TUI boundary checks](../../tests/architecture/tui_boundaries.py) enforce import direction, acyclic modules and packages, and constructor limits. Run `python -m tests.architecture.tui_metrics` for the current structure.

## Core measurements

To measure the working tree against the latest commit, run `python -m tests.architecture.core_metrics --baseline HEAD`. It counts physical Python lines under `ouro/`, excludes the TUI from the core total, and reports port sizes, constructor sizes, composition bindings and dependency violations. The working-tree count includes untracked source files. [Measurement script](../../tests/architecture/core_metrics.py)

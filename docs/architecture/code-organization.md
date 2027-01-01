# Source map

Find the operation you want to change, then follow its entry point to the module that owns the rule or external interaction.

| Operation | Source entry | Rule or external boundary |
|---|---|---|
| Resolve the local home | [Local primitives](../../ouro/local/) | `resolve_home` selects the home path. File access, permissions, locks and subprocesses have separate modules. |
| Parse and run a command | [Command modules](../../ouro/cli/commands/) | Each domain owns its arguments and handlers. The provider grammar lives in [provider_parser.py](../../ouro/cli/commands/provider_parser.py). |
| Format CLI output | [CLI I/O](../../ouro/cli/io.py) | Commands share JSON encoding, diagnostics and exit codes. |
| Accept input | `ouro/app/sessions/` | The ledger commits the input receipt, resource ownership and queue position. |
| Read sessions | [SessionTools](../../ouro/app/sessions/reading.py) | Static tools use a [SQLite snapshot](../../ouro/adapters/sqlite/exchange.py) and the kernel's public exchange projection. |
| Consume session references | [Session context](../../ouro/kernel/session_context.py) | The ledger commits input and harness records together. The terminal selects identities and renders labels. |
| Admit files | `ouro/app/sessions/attachments.py` | The receipt identifies uploads by resource ID. Request preparation resolves the current path and bytes for the requesting session. |
| Publish resources | `ouro/adapters/sqlite/resources.py` | Uploads, tool observations and branch copies publish independent files with the owning rows. |
| Transfer session trees | `ouro/adapters/sqlite/archive.py` | ZIP entries carry the selected session files. |
| Schedule and drive a turn | [Execution engine](../../ouro/app/execution/engine.py) | `SessionScheduler` queues eligible sessions. `RunAttempt` supplies the session scope and capabilities to the turn pipeline. |
| Prepare model input | [PreparedTurn](../../ouro/app/context/__init__.py) | Keep the request, resolved provider and private program directory together until the model response is admitted. |
| Group calls | [Submission](../../ouro/kernel/submission.py) | Freeze targets and batch boundaries, advance the cursor and reconstruct skipped receipts. |
| Authorize a call | [CallAuthorization](../../ouro/kernel/authorization.py) | Verify binding and workspace consistency, apply phased hook and review decisions, evaluate live requirements against earned grants, and settle approvals or unattended declines. |
| Review risky calls | [RuleApprovalReviewer](../../ouro/app/execution/reviewers.py) | Deterministic reviewer (no file reads, existence probes, or history queries) for `review` mode and batch-cached bounded context builder for pluggable semantic reviewers. |
| Execute tools | [ToolBatchExecutor](../../ouro/app/execution/tools.py) | Run phased `before_tool_call` hooks, validate final arguments, evaluate policy and approval review, handle unattended interactions, and persist starts, waits and outcomes for native calls and program steps. |
| Resume a program | [ProgramProgress](../../ouro/kernel/program.py) and [ProgramExecution](../../ouro/app/execution/programmatic.py) | The kernel checks step identity, settlement and stop conditions. The coordinator replays observations through the interpreter and publishes one parent receipt. |
| Settle a batch | `ouro/app/execution/settlement.py` | Prepare hooks, mode updates and ordered receipts for the batch transaction. |
| Close a model exchange | `ouro/kernel/message.py` and `ouro/kernel/submission.py` | The kernel matches receipts and selects missing results. The SQLite ledger commits them with termination or input takeover. |
| Change a session mode | `ouro/app/extensions/` | Release decisions cover the owning activation, pending inputs and suspended calls. |
| Declare Agent controls | [Built-in Agent tools](../../ouro/tools/builtin/agents.py) | Define parameters and default routing alongside other built-ins. Only offer `SpawnAgent` when an eligible profile exists. |
| Control delegated agents | [AgentTools](../../ouro/app/agents/controls.py) and [Agents](../../ouro/app/agents/delegation.py) | [Bootstrap](../../ouro/bootstrap.py) binds visible controls to `AgentTools` once the catalog includes plugin and MCP tools. `AgentTools` handles calls and waits. `Agents` enforces parent authority and budgets. |
| Schedule a task | `ouro/app/tasks/` | Each claimed occurrence owns one execution and session input. Time and settlement rules live in `ouro/kernel/`. |
| Expose capabilities | [Bootstrap](../../ouro/bootstrap.py) | `EngineSnapshot` combines native tools, routes and reviewers with a pinned plugin catalog. The engine injects the snapshot factory into sessions, settings and execution. |
| Publish plugin contributions | [ExtensionHost](../../ouro/adapters/plugins/host.py) | The host loads packages and drains readers when packages retire. Agent profile edits and user MCP changes refresh only the native tool inventory. |
| Query live views | `ouro/app/engine.py` | `observe` projects snapshots, histories, interactions and run state. The server serializes each event as an SSE frame. |
| Attach a window | `ouro/server/client.py` | Endpoint discovery and local authentication precede the snapshot-first subscription. |
| Recycle a tree | `OuroEngine.trash_tree` | The engine stops members in scope. SQLite compares the confirmed member identities within the transaction that publishes the recovery record. |

The composition root wires concrete storage, provider, tool and extension implementations. Domain code uses the standard library. Application use cases depend on inner contracts. The SQLite adapter maps those contracts to indexed columns, transactions and resource files.

The normalized database identifies its layout with SQLite application ID and user version 15. Session archive manifests use [version 9](../specs/data-transfer.md). The database adapter creates a fresh database for a new home and upgrades version 14 by adding local session tool grants.

## Terminal host

[entry.py](../../ouro/tui/entry.py) prepares the terminal before loading the Textual application. The six domains under [ouro/tui](../../ouro/tui/) separate the launch path, window operations and reusable controls.

| Domain | Responsibility and dependency direction |
|---|---|
| [runtime](../../ouro/tui/runtime/) | `HostClient` and the window share one `SessionState` for selection, workspace and permissions. `SessionGateway` sends engine requests. `ConfigGateway` handles static local configuration, accounts and offline transfer. Stream decoding, projections and `WindowState` are independent of Textual. |
| [terminal](../../ouro/tui/terminal/) | Startup, drivers, clipboard, Strip composition, wrapping, presentation, theme tokens and TCSS. Startup postpones framework imports until terminal handoff. |
| [ui](../../ouro/tui/ui/) | Generic choice lists, editors, forms and widgets. Only the standard library, Textual, Rich and terminal primitives are available here. |
| [workspace](../../ouro/tui/workspace/) | [`Workspace`](../../ouro/tui/workspace/assembly.py) connects the flows for a [window](../../ouro/tui/workspace/window.py). Session and history flows install observations and page the transcript. Input and completion handle drafts, files and commands. The composer, conversation, interaction panels and welcome pages communicate through messages and narrow callbacks. |
| [workflows](../../ouro/tui/workflows/) | Menus and configuration flows use `WorkflowContext` and generic UI primitives. They access window operations through the contracts defined by their callers' needs. |
| [app.py](../../ouro/tui/app.py) | `OuroTuiApp` binds keys, composes widgets, manages mount and shutdown, and routes Textual events to the workspace. |

The optional [theme package](../../packages/tui-themes/) uses the `WelcomeStyle`, `WelcomePage`, and `ThemePackage` contracts. Run `python -m dev.architecture.tui_metrics` for the current structure.

## Core measurements

To measure the working tree against the latest commit, run `python -m dev.architecture.core_metrics --baseline HEAD`. It counts physical Python lines under `ouro/`, excludes the TUI from the core total, and reports port sizes, constructor sizes, composition bindings and dependency violations. The working-tree count includes untracked source files. [Measurement script](../../dev/architecture/core_metrics.py)

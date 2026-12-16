# Python plugins and MCP tools

A trusted Python package supplies a module named `plugin.py`. Its synchronous `register(context)` returns one `PluginRegistration`. The engine owns the module, its background services, its MCP connections and its contributions. CLI and TUI clients of the same home manage the same engine and see its published catalog.

## Registration

| Primitive | Contributions and behavior |
|---|---|
| Capabilities | Tools, commands, skill documents and MCP servers. A package can supply a dynamic tool factory and call `context.invalidate_tools()` when its inventory changes. |
| Hooks and session modes | Hooks run in priority order at `on_input`, `before_model_request`, `before_tool_call`, `after_tool_call`, `on_turn_complete`, `on_run_finished` and `on_event`. Mode-scoped hooks observe the applicable activation. Modes declare their exclusive domain and branch policy. |
| Engine extensions | Provider factories, run drivers, compaction strategies and background services. The host starts and closes services. |

The SDK keeps `Tool(exclusive=True)` and accepts `parallel=True` for independent calls. The two flags are mutually exclusive. Existing definitions default to serial execution. A valid `Result` reaches the post-tool hook even when `is_error=True`. Host rejections and broken returns bypass that hook. A plugin requesting continuation without input resumes any unfinished exchange with the original Driver and budget.

A run attempt takes a capability snapshot. The host checks current permission before tool execution. Tool starts and outcomes are separate durable facts. A process restart can distinguish an unstarted call, an unknown outcome and a recorded result. An unanswered approval or user interaction belongs to the session and its tool batch. Removing a mode releases its owned input and settles the associated suspended work.

SDK tools may describe structured results in `Tool.result_schema` and set `ptc_by_default` (default true). A user override applies in either direction. EnterPlanMode, ExitPlanMode, CreateGoal and UpdateGoal default to native delivery. Scheduling and permission decisions remain independent of this preference.

For an exclusive tool, `Result.decision_summary` can supply a public description of a decision in up to 512 characters. The host keeps it separate from ordinary results and includes it in a failed or aborted program receipt once the step commits. Without a usable summary, the host reports the tool, outcome and any confirmed mode edits. It never copies arbitrary tool output into a diagnostic. Keep private documents, credentials and paths out of summaries. Mark any omitted feedback and distinguish unattended policy from user approval.

## Installation and activation

Each owner has one installed package, one configuration and one private data directory. OURO installs user packages in a disabled state. Enabling a package loads its code. A second installation with the same ID fails with a conflict.

Updating replaces the installed package and preserves its configuration and enabled state. The host validates the candidate configuration and builds the active catalog before publishing the replacement. A failed update leaves the installed package and its settings available.

The package can be installed from a local directory, archive or Git source. An optional `pyproject.toml` supplies project metadata. The install command accepts an explicit owner name. The package entry point can import sibling modules and read assets relative to `context.package_dir`. Package queries include author names from the project table. An optional PNG declared by a package-relative path in `tool.ouro.icon` is returned inline when its content is available and at most 512 KiB. Clients own image presentation.

Disabling removes the owner's current contributions and releases its session modes. The host lets outstanding snapshots drain before closing their services.

Uninstalling removes the user package and its stored configuration. Private data remains under `extensions/data/<owner>` until explicitly purged. Built-in packages can be enabled and disabled. Their code ships with OURO.

## Host operations

`plugin list` and `plugin show` display the published installation. Use `plugin install SOURCE` to install, `plugin update OWNER SOURCE` to update, `plugin enable OWNER` and `plugin disable OWNER` to change activation, and `plugin remove OWNER` to uninstall. The TUI provides the same operations. `plugin commands` lists the command catalog and `plugin run-command` executes a standalone command or a command in the selected session.

Package code and external MCP tools use their respective Python and MCP interfaces. The engine persists session and tool facts through its storage ports. Configuration belongs to the installed owner. A package can declare ordinary settings and credential slots in `configuration.schema.json`.

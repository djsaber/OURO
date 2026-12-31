# Plugins, skills and MCP servers

An OURO home can expose capabilities through trusted Python packages, skill documents and Model Context Protocol (MCP) servers. The engine publishes the active catalog to sessions. The source determines how a capability is discovered, how it runs and when it becomes unavailable.

| Source | What becomes available | When it changes |
|---|---|---|
| Plugin | Python tools, commands, hooks, services or other contributions | The engine publishes a validated registration. |
| Skill | Instructions and supporting resources | Discovery updates the catalog. Selection loads the document. |
| MCP server | Tools from a process or remote endpoint | A connection publishes its inventory. Disconnecting withdraws it. |

## Python plugins

The current contract is `ouro.sdk.plugins.SDK_VERSION = 4`. Plugins use the matching SDK directly.

A trusted Python package supplies a module named `plugin.py`. Its synchronous `register(context)` returns one `PluginRegistration`. The engine owns the module, its background services, its MCP connections and its contributions. CLI and TUI clients of the same home manage the same engine and see its published catalog.

### Installation and activation

Each owner has one installed package, one configuration and one private data directory. OURO installs user packages in a disabled state. Enabling a package loads its code. A second installation with the same ID fails with a conflict.

Updating replaces the installed package and preserves its configuration and enabled state. The host validates the candidate configuration and builds the active catalog before publishing the replacement. A failed update leaves the installed package and its settings available.

The package can be installed from a local directory, archive or Git source. An optional `pyproject.toml` supplies project metadata. The install command accepts an explicit owner name. The package entry point can import sibling modules and read assets relative to `context.package_dir`. Package queries include author names from the project table. An optional PNG declared by a package-relative path in `tool.ouro.icon` is returned inline when its content is available and at most 512 KiB. Clients own image presentation.

Disabling removes the owner's current contributions and releases its session modes. The host lets outstanding snapshots drain before closing their services.

Uninstalling removes the user package and its stored configuration. Private data remains under `extensions/data/<owner>` until explicitly purged. Built-in packages can be enabled and disabled. Their code ships with OURO.

### Registration

| Primitive | Contributions and behavior |
|---|---|
| Capabilities | Tools, commands, skill documents and MCP servers. A package can supply a dynamic tool factory and call `context.invalidate_tools()` when its inventory changes. The SDK and host both reject `policy`, `tool_policy_overrides`, `trust_annotations` and `tool_effect_overrides` in `sdk.MCP.config`. The host checks its own copy before connecting. |
| Hooks and session modes | Hooks run in priority order at `on_input`, `before_model_request`, `before_tool_call` (with `phase="transform"` before schema validation or `phase="guard"` after validation with final arguments and any trusted `file_scope`; default `"guard"`), `after_tool_call`, `on_turn_complete`, `on_run_finished` and `on_event`. Mode-scoped hooks observe the applicable activation. Modes declare their exclusive domain and branch policy. |
| Engine extensions | Provider factories, run drivers, compaction strategies, `ApprovalReviewer` adapters (`approval_reviewers`) and background services. The host starts and closes services. |

OURO reserves `SpawnAgent`, `SendAgentMessage` and `InterruptAgent` for child session control. The host also reserves `RunCode`, `ListSessions` and `ReadSession`, even when the corresponding capability is disabled. Static contributions take precedence. If a dynamic inventory fails or a bundled MCP server reconnects with conflicting tools, the engine logs the error and withdraws that inventory until its next refresh.

Plugin owners use one or more dot-separated lowercase identifiers. Bundled MCP server IDs combine owner and server names. When that label exceeds 64 characters or contains unsupported characters, the engine uses a sanitized prefix and a stable suffix.

`sdk.Tool` takes positional `(name, description, invoke)` with keyword-only optional fields: `parameters`, `effect` (`"control"`, `"read_only"`, `"state_changing"`, or `"unknown"`), `describe_file_scope` (optional declaration of the complete local effects using `sdk.FileScope`), `result_schema`, `exclusive` and `parallel` (both default to false and cannot both be true), `ptc_by_default` (default true), `resumable`, and `supports_unattended`. Tools never declare user policy overrides; user overrides live strictly in host configuration. Existing definitions default to serial execution. A valid `Result` reaches the post-tool hook even when `is_error=True`. Host rejections and broken returns bypass that hook. A plugin requesting continuation without input resumes any unfinished exchange with the original Driver and budget.

Tools declare only `additive` and `paths`. The host supplies `base_dir` and `resolved_paths` in the guard event's `file_scope` and the reviewer's `call.file_scope`. Resolved targets correspond to the declared paths in order. The host ignores resolution fields supplied by tools. If resolution fails, `resolved_paths` is null and the call cannot execute with that scope.

A run attempt pins a read-only capability view. The engine reuses that view until the native tool inventory, agent definitions or plugin catalog changes. A conflicting user MCP tool is hidden and logged while the plugin owns that name. Invalid agent configuration disables spawning until the file is repaired.

The host checks current permission and workspace/binding integrity before tool execution. Tool starts and outcomes are separate durable facts. A process restart can distinguish an unstarted call, an unknown outcome and a recorded result. An unanswered approval or user interaction belongs to the session and its tool batch. Removing a mode releases its owned input and settles the associated suspended work.

SDK tools may describe structured results in `Tool.result_schema` and set `ptc_by_default` (default true). A user override applies in either direction. See [built-in routing defaults](tools-and-interactions.md#programmatic-tool-calling). Scheduling and permission decisions remain independent of this preference.

For an exclusive tool, `Result.notice` can supply a public description of a decision in up to 512 characters. The host keeps it separate from ordinary results and includes it in a failed or aborted program receipt once the step commits. Without a usable summary, the host reports the tool, outcome and any confirmed mode edits. It never copies arbitrary tool output into a diagnostic. Keep private documents, credentials and paths out of summaries. Mark any omitted feedback and distinguish unattended policy from user approval.

Commands can also supply `Result.notice` to control what the terminal displays. An empty notice suppresses command output. A tool guard can check `controls_agents` to identify operations that direct another agent. This flag is independent of the execution effect.

Mode state is private to its owner. A plugin can assign a stable `ModeEdit.usage_binding` and read measured usage with `session.tokens_used(binding)`. Omit the binding while paused. An `after_tool_call` state update retains the binding when it omits `usage_binding`. Explicit null clears it. By default the next model request can receive context from the mode hook. Set `ModeEdit.context_delivered=True` when the tool receipt already carries that context. Native and programmatic tools share this rule.

A session command may set `Result.input_action` to `hold`, `resume` or `cancel` its own outstanding inputs, even without a mode edit or a new batch. New inputs append after this action. To replace a batch, cancel the earlier inputs in the same result. Independently, `Result.run_action` can stop the current run or request continuation.

### Decisions and questions

Return `Question(request.to_json(), mode_id)` to bind a decision to the current mode activation. A `ReviewRequest` from `ouro.sdk.plugins.interactions` carries `type="review"`, a title, displayed body, prompt, optional error and a non-empty list of actions. Each `ReviewAction` supplies a unique key, label and optional description. An action may offer labeled options or require feedback, with its own prompt. For example, a backup plugin can offer a storage location and a separate action to request more information.

On resume, reconstruct the request with `ReviewRequest.from_json(call.question)` and validate the selected action and its fields with `request.answer(call.answer["value"])`. The plugin checks content freshness and handles unattended policy separately. Keep private identifiers in plugin state. Use `AskUser` for field-based questions with independent choices and free-form answers. Both use the same question wait and answer transport.

### Host operations

`plugin list` and `plugin show` display the published installation. Use `plugin install SOURCE` to install, `plugin update OWNER SOURCE` to update, `plugin enable OWNER` and `plugin disable OWNER` to change activation, and `plugin remove OWNER` to uninstall. The TUI provides the same operations. `plugin commands` lists the command catalog and `plugin run-command` executes a standalone command or a command in the selected session.

## Plugin settings

Each installed package owns one settings record. Updating the package retains its settings and private data. Uninstalling removes the settings record. A subsequent install starts with its own configuration.

### Static discovery

An optional `configuration.schema.json` in the package root defines the settings form and validation contract. Discovery reads this document without executing package code. The schema uses JSON Schema Draft 2020-12 with local references. Settings are finite JSON objects. The schema adapter applies deterministic defaults, preserves explicit nulls and reports field paths for invalid values. The same adapter serves preview, save and activation.

### Values and constraints

The root schema explicitly declares an object. Fields accept all finite JSON values. The validator preserves object keys, numbers, empty values and explicit nulls. It supports arrays and tuples, dynamic properties, local and recursive references, boolean schemas, combinations, conditional and dependent schemas, and the rules for unevaluated properties and items. Required vocabularies must be supported.

Format keywords provide editing hints. Titles, examples and descriptions are plain display text. Authorization and secret handling use explicit settings and credential slots.

Scalar controls edit values directly. For structures without a dedicated control, the host offers a complete JSON editor. Both paths submit the same whole object. A package checks runtime requirements such as account permissions where it uses the configured resource.

### Defaults

Package callbacks receive a recursively read-only configuration. `context.config_values()` returns a detached JSON object for command or tool output. Required slots must resolve before package code loads.

Normalization works on a detached object. It fills absent properties with declared defaults and follows local references. It creates a missing parent only when the parent itself has a default. It traverses existing array items without creating elements.

Defaults inside alternative or conditional branches serve as suggestions. Explicit false, zero, null and empty values survive normalization and undergo ordinary validation. The schema must have finite, consistent defaults that satisfy the applicable constraints.

A draft replaces the complete values and credential maps. A disabled package can await required settings. Activation and configuration publication require a valid candidate.

### Composite schema example

This schema defaults to an empty list of entries in basic mode. Extended mode requires a limits object. Each entry contains either text or a string and number pair.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {
    "mode": {"enum": ["basic", "extended"], "default": "basic"},
    "entries": {
      "type": "array",
      "items": {"$ref": "#/$defs/entry"},
      "default": []
    },
    "limits": {
      "type": "object",
      "propertyNames": {"pattern": "^[a-z][a-z0-9_]*$"},
      "additionalProperties": {"type": ["integer", "null"], "minimum": 0}
    }
  },
  "required": ["mode", "entries"],
  "additionalProperties": false,
  "if": {"properties": {"mode": {"const": "extended"}}, "required": ["mode"]},
  "then": {"required": ["limits"]},
  "$defs": {
    "entry": {
      "oneOf": [
        {
          "type": "object",
          "properties": {
            "kind": {"const": "text"},
            "value": {"type": "string", "minLength": 1}
          },
          "required": ["kind", "value"],
          "additionalProperties": false
        },
        {
          "type": "object",
          "properties": {
            "kind": {"const": "pair"},
            "value": {
              "type": "array",
              "prefixItems": [{"type": "string"}, {"type": "number"}],
              "items": false,
              "minItems": 2
            }
          },
          "required": ["kind", "value"],
          "additionalProperties": false
        }
      ]
    }
  }
}
```

### Credential bindings

The schema may declare `x-ouro-credentials`, an object keyed by package-local slot. Each slot can supply a title, description and required flag. A host saves either an `env:NAME` reference or an inline credential for the slot. `context.credential(slot)` resolves the binding for the running package. Public configuration output masks inline values. An explicit private export includes the bindings so the owner can edit and reimport a complete draft.

### Editing and publication

The editor captures the owner, values object and credential bindings. Preview returns field-specific issues, normalized values and whether applying the draft changes the settings.

Configuration for a disabled package is stored locally. Saving for an active package prepares its registration and publishes the catalog and settings together. A failed candidate leaves the current registration usable. The next run attempt sees the published capabilities.

The CLI exposes `plugin configuration OWNER` and `plugin configure OWNER`. The TUI uses the same shared local engine for editing and preview. The form supports typed scalar controls and JSON editing for compound values. Validation and save failures keep the draft available to the user.

## Skills

A skill is a directory containing `SKILL.md` and optional resources. Discovery reads only the YAML header of each direct child package. A nonempty string `name` and `description` are required. Unreadable documents, malformed YAML, and missing fields produce diagnostics that identify the file. Loading a selected skill preserves the full text and additional author fields.

### Sources

The native user directory is `<home>/skills`. The home comes from `--home`, `OURO_HOME`, or `~/.ouro`, in that order. The other user sources are `.agents/skills`, `.claude/skills`, and `.codex/skills` under the system user directory. Changing the OURO home leaves those roots in place.

Project sources use `.ouro/skills`, `.agents/skills`, `.claude/skills`, and `.codex/skills` under the selected workspace. Resumed sessions use their saved workspace. A draft without a workspace uses global sources. CLI discovery defaults to the working directory and accepts `--workspace PATH`.

Additional user paths in `skills.paths` resolve relative to the OURO home or use absolute paths. Additional project paths resolve inside the selected workspace. Normalized fixed user paths take precedence over project and duplicate configured roots. Disabling a user root cannot expose it through a project scan.

### Identity and preferences

A package identity combines its source scope and folder name. Fixed scopes include `ouro.user` and `codex.user`. A project scope includes the workspace file URI. A custom root adds its own URI. `ouro skills roots --json` reports the paths and scopes, including missing directories.

Duplicate declarations for the same identity and location merge. Conflicting locations exclude that identity and produce a diagnostic. Distinct packages may share a display name.

`skills.disabled_domains` accepts `agents`, `ouro`, `codex`, and `claude`. `skills.disabled_granularities` accepts `global` and `project`. Both default to empty. Both switches must allow a directory. A package-specific preference in `skills.disabled_packages` follows scope and folder across updates.

An active plugin contributes skills under `plugin:<plugin_id>`. Directory switches do not affect these declarations. Disabling a plugin skill leaves other capabilities active.

### Management and model requests

`ouro skills show`, `enable`, and `disable` use the folder name and default to `ouro.user`. Supply the full `--scope` for other sources. `validate` also accepts a package path. A valid scan needs at least one cataloged package and no loading errors.

Discovery runs when a caller queries the directory, submits explicit references, or prepares a model request. The engine combines enabled packages and active plugin declarations. `<available-skills>` lists names, descriptions, and document paths. A model can read instructions and resolve resources relative to the document. The session's tool restrictions still apply.

### Explicit references

At the start of the composer, `@skill` opens a searchable list. `Space` selects multiple packages, `Enter` accepts them, and `Esc` restores the draft. Filtering uses the open list. A late directory read cannot update a closed menu or another session.

Each draft reference retains scope, folder, and order. The CLI accepts repeatable `--skill NAME` arguments. Both clients submit references to the engine. After input hooks accept the submission, the engine resolves the packages for the session workspace and active plugins. It records the instructions, absolute document paths, and resource directories in the user message. Missing or disabled selections produce an editable error.

A single input can combine skills, file references, and text. Accepted input retains its instructions across queuing, retry, and restart. A full fork keeps those instructions. Editing and resubmitting resolves the packages again. Compaction represents covered messages through the summary.

## MCP connections

The shared engine owns local and remote server connections for a home. A terminal window subscribes to status and can request configuration changes. A connection failure leaves unrelated runs available.

### Configuration

`config/mcp.json` stores entries under `mcp.servers`. OURO assigns stable internal IDs. Display names must be unique and nonempty after trimming. Name matching is case-sensitive. Renaming preserves the ID and all tool addresses. Public configuration excludes the internal ID and masks inline credentials.

- A stdio entry needs a command and may specify arguments, a working directory, and an environment. Only explicitly allowed environment names are inherited. Credential keys identify child environment variables.
- Streamable HTTP and SSE entries require an HTTP or HTTPS URL. They reject process settings. Public headers and credential references are separate. Credential keys identify headers.
- Timeout, health checks, retry counts, and backoff must meet their configured bounds. `auto_start` defaults to false. Startup connects only enabled entries selected for automatic startup.

The store validates and atomically replaces the configuration under a lock. It rejects unknown or removed fields, including the legacy `permission_mode`. Use `policy` for a server default and `tool_policy_overrides` for a complete map keyed by remote tool name. Supplying a collection replaces it, and an empty collection clears it. The MCP form preserves a map left blank.

The approval picker and `ouro mcp set --tool-policy` use `tool_policy_changes` to patch individual entries under the same lock. Repeat the option to change several tools. `--tool-policy search=clear` removes only the override for `search`, while `--clear-tool-policies` removes every per-tool override. Switching transport clears incompatible fields. A terminal save commits before connecting. If reconciliation fails, the engine attempts to restore the affected entry and apply the restored value.

### Connection lifetime

One asynchronous owner per server enters and exits the SDK transport context. Concurrent starts share a result. Startup negotiates capabilities and reads every page of `tools/list`. A successful connection publishes the complete inventory atomically.

An inventory notification wakes the owner. Manual and automatic discovery publish in request order on the current connection. A failed refresh retains the last valid inventory. A disconnect withdraws the server's tools. Health checks, transport loss, and connection errors can trigger bounded exponential backoff. Exhausted retries leave the server in `failed`.

`GET /v1/mcp` returns current status. `GET /v1/mcp/stream` sends status snapshots over SSE and can combine successive changes. Connections continue independently of observers. Shutdown releases sessions, HTTP clients, streams, pipes, and child processes.

### Calls and diagnostics

The exposed tool name is `<server_id>__<remote_tool_name>` for every MCP server. The server receives the original remote name and arguments. Invalid names, duplicate tools, oversized addresses or invalid schemas prevent publication.

- A user-configured server can set `policy` (`allow`, `ask` or `deny`), `tool_policy_overrides`, `trust_annotations` (default `false`) and `tool_effect_overrides` (`read_only`, `state_changing` or `unknown`). MCP tools cannot declare `control` or file scope.
- For a bundled server the host constructs `server_id` as `<owner>-<server_name>`. For example, plugin `notes` with server `demo` exposes `notes-demo__Save`. Its canonical identity is `notes:notes-demo__Save`. The host looks up that identity in `permissions.tools` and the owner in `permissions.plugins`.

Local processes use host permissions and remote calls use the server's account privileges.

When programmatic tool calling (PTC) is enabled, MCP tools default to programmatic calls. A routing override uses the registered identity `ouro.host/tools/<server_id>__<remote_tool_name>` (or `<owner>:<exposed_name>` for plugin-bundled MCP). Only local configuration can change routing. The directory uses the advertised input and output schemas. Programs may handle a valid error result and continue. A transport or protocol failure stops the program before its next dispatch.

MCP tools default to serial scheduling. A valid `isError=true` response completes the call with an error observation. A disconnected client before send or an explicit rejection proving no execution yields a host failure. Cancellation before dispatch produces `aborted`. After dispatch, losing a result can leave `unknown_outcome`. Reconnection restores service for later calls without replaying the interrupted operation.

Discovery reports remote annotations. A local effect override takes precedence. Otherwise `destructiveHint=true` or `readOnlyHint=false` yields `state_changing`. An isolated `readOnlyHint=true` yields `read_only` only with `trust_annotations=true`. All remaining cases use `unknown`, including untrusted read-only claims. Plan mode, child grants, the program directory, hooks and recovery use the execution effect. A stored child grant must match that effect.

`ouro mcp check "Display name"` creates a temporary enabled connection, performs one handshake and discovery without reconnection, and closes it. It reports original remote names and leaves saved settings intact. Invalid configuration exits with code 2 and a failed check with code 3.

## Provider streams

A provider receives rendered model messages with semantic envelopes and ordered tool receipts. Each `Chunk` names its event kind. Text and reasoning use `text`. Other events carry `tool_call_delta`, `continuation`, `retry`, `completion`, `usage` or `error_code` as appropriate. The host records completion usage even when the response is unusable.

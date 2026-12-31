# Write an OURO plugin

A Python package exposes `register(context)` from `plugin.py`. The engine imports this entry point when activating the package. The context provides its owner ID, package directory, private data directory, selected OURO home, configuration, credential lookup and tool invalidation callback. Use `context.data_dir` for plugin data. The built-in `agent_context` package discovers workspace instructions relative to `context.home`. The registration describes capabilities, hooks and session modes, and engine extensions. See the [SDK](../../ouro/sdk/plugins/__init__.py).

## Declare a command

With the OURO CLI installed, run `ouro plugin scaffold ./starter --plugin-id dev.example.starter --name "Starter"` in a directory where `starter` does not exist. Put this command in `starter/plugin.py`, replacing the generated example.

```python
from ouro.sdk.plugins import Capabilities, CommandContext, PluginContext, PluginRegistration, StandaloneCommand


async def hello(context: CommandContext, argument: str) -> str:
    return f"Hello, {argument.strip() or 'OURO'}!"


def register(context: PluginContext) -> PluginRegistration:
    command = StandaloneCommand("hello", "Return a greeting.", hello)
    return PluginRegistration(Capabilities(commands=(command,)))
```

A `Command` receives the selected session and returns a `Result`. A `StandaloneCommand` receives the selected workspace and a scoped text-generation function through `CommandContext`. The engine records its model usage against the owning plugin. The [model review example](../../examples/plugins/model-review/plugin.py) shows explicit route selection.

## Test the command

Validate and install the package in a separate home. Enabling it loads the Python code into the engine. The last command should print `Hello, world!` without calling a model.

```bash
ouro plugin validate ./starter --json
ouro plugin install ./starter --home ./.ouro-dev
ouro plugin enable dev.example.starter --home ./.ouro-dev
ouro plugin run-command dev.example.starter:hello world --home ./.ouro-dev
```

## Declare capabilities and hooks

Tools specify their argument schema, capability effect (`control`, `read_only`, `state_changing`, or `unknown`), and optional `describe_file_scope` resolver returning `sdk.FileScope` for `review` mode and file-scoped guards. User policy overrides live in host configuration rather than on tool definitions. The engine records starts and outcomes around execution. A skill points to its package resource.

For tools supplied by `dynamic_tools`, call `context.invalidate_tools()` when the inventory changes. See the [dynamic tools example](../../examples/plugins/dynamic-records/plugin.py).

For servers declared in `Capabilities.mcp`, OURO discovers tools on connection and refreshes them on `notifications/tools/list_changed`. A disconnect withdraws the server's tools until discovery succeeds again. The next model request sees the updated catalog. The plugin does not need to call `context.invalidate_tools()` for these changes.

A hook declares its point, priority, optional `phase` (`"transform"` or `"guard"` for `before_tool_call`), and optional mode scope. Mode edits and inputs in a command result are submitted together. A mode release withdraws its owned pending inputs and settles its owned tool wait. The [plan plugin](../../ouro/builtin_plugins/plan/plugin.py) shows how to scope hooks to an activation.

## Extend execution

Register a provider to supply model chunks, a driver to coordinate model requests and tool batches, an `ApprovalReviewer` to evaluate tool calls in `review` mode, or a compaction strategy to synthesize shorter context. A background service has start and close methods. Its lifetime follows the registration and outstanding readers. Examples include a [provider](../../examples/plugins/faux-provider/plugin.py) and a [run driver](../../examples/plugins/review-driver/plugin.py).

## Publish and configure

Set the owner in `[project].name` and the release in `[project].version` in `pyproject.toml`. An optional `[tool.ouro].display-name` supplies a human-readable label. A package can declare ordinary values and credential slots in `configuration.schema.json`. Read ordinary values from `context.config` and credentials through `context.credential(slot)`. Keep package assets relative to `context.package_dir` and owner data in `context.data_dir`.

Install and update from a local directory, archive or Git source. Supply `--ref` or `--subdirectory` to choose a Git revision or package root. The engine keeps the owner's configuration through update. Activation validates the candidate settings and prepares the new registration. The [configuration example](../../examples/plugins/configuration-playground/) contains a working schema.

# OURO plugin examples

Each directory contains an installable package. Start with [plugin management](../../docs/guides/extensions.md#install-and-manage-plugins) for the CLI or [plugin development](../../docs/development/plugin-development.md) for the Python API.

## Commands, configuration and hooks

| Example | What to look for |
|---|---|
| [In-process command](inprocess-command/plugin.py) | Register a command and return a result. |
| [Configuration playground](configuration-playground/README.md) | Edit settings and read the active values in a command. |
| [Declarative skill](declarative-skill/plugin.py) | Register a skill from the package directory. |
| [Observer](inprocess-observer/plugin.py) | Log the outcome of a run with an `on_run_finished` hook. |
| [Prompt policy](inprocess-prompt-policy/plugin.py) | Reject input containing a demonstration marker. |
| [Dynamic records](dynamic-records/README.md) | Update the available tools when a record changes. |

## Models and execution

| Example | What to look for |
|---|---|
| [Faux provider](faux-provider/README.md) | Stream a fixed response without contacting a service. |
| [Model review](model-review/README.md) | Select a model for a standalone command. |
| [Review driver](review-driver/README.md) | Request model output and resume a suspended tool batch. |
| [Delegating driver](delegating-driver/README.md) | Delegate to reader agents and review the results. |

## Integrations

[DeepSeek Search](deepseek-search/README.md) and [Tavily Search](tavily-search/README.md) connect to external services. [UI Workbench](ui-workbench/README.md) can build local comparison boards and optionally use browser and media integrations.

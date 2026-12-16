# Behavior specifications

Use these pages to check accepted inputs, stored state, results and failure behavior. Each page follows a complete operation or a related set of decisions.

## Sessions and execution

| Specification | Coverage |
|---|---|
| [Session lifecycle](runtime.md) | Input admission, run transitions, live views, reconnection, editing and continuation |
| [Tools and interaction](tools-and-interactions.md) | Native and programmatic calls, permissions, scheduling, built-in tools and cancellation |
| [Automation and delegation](automation.md) | Unattended work, scheduled occurrences, session goals, child authority and result delivery |
| [Model input](model-input.md) | Files, workspace references, resource ownership, context budgets and compaction |
| [Session persistence](session-persistence.md) | Transactions, history, titles, tool checkpoints, recovery, branches and trash |
| [Data transfer](data-transfer.md) | Archive selection, validation, conflicts, publication and rollback |

## Models and accounts

| Specification | Coverage |
|---|---|
| [Providers and endpoints](provider-configuration.md) | Built-in presets, template updates, instance configuration, routing and model capabilities |
| [Provider authentication](provider-authentication.md) | Login, account bindings, credential storage, refresh, request retries and subscriptions |
| [Protocols and replay](provider-protocols.md) | Adapter selection, conversation projection, streaming, token counts and native continuation |
| [Usage and billing](usage-and-billing.md) | Consumption, budgets, cost reports, adjustments and audit history |

## Extensions and clients

| Specification | Coverage |
|---|---|
| [Extensions](extensions.md) | Plugin registration and settings, skill discovery and MCP connections |
| [CLI and terminal](cli-and-hosts.md) | Options, exit codes, interaction identity, shortcuts, commands and preferences |

## Writing a specification

State the supported operation and its prerequisites. Give exact input names, accepted values, defaults and units where they affect the result. Describe observable output, persistent changes and failure behavior. For operations that can pause, specify what permits continuation and what happens to earlier work.

Use a table for comparable cases and a runnable example for inputs that are easy to misread. Distinguish an omitted value from an explicit empty value when their effects differ. Each rule should be precise enough to support a regression test.

## Maintenance

Use a short, lowercase topic name with hyphens between words. List each page under the relevant heading above. Update a rule when its observable behavior changes. Check defaults, boundary values and failure cases against the implementation and run examples in a disposable home.

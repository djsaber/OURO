# Behavior specifications

These pages define what OURO accepts, what it returns or stores, and what happens when an operation fails.

## Execution

- [Sessions, runs, and state transitions](runtime.md)
- [Tool permissions, interaction, and cancellation](tools-and-interactions.md)
- [Unattended execution and automatic approval](afk.md)
- [Child agent authority and result delivery](subagents.md)
- [Task schedules and executions](automated-tasks.md)
- [Context budgets and compaction](context-and-compaction.md)

## Session data

- [Persistent records and transaction boundaries](session-persistence.md)
- [Live updates, reconnection, and window synchronization](session-observation.md)
- [Edits, truncation, and continuation](session-undo.md)
- [File uploads and workspace references](attachments.md)
- [Resource ownership and background work](resources-and-supervision.md)
- [Data transfer, archive validation, and conflicts](data-transfer.md)
- [Usage reports, billing adjustments, and budgets](usage-and-billing.md)

## Models and providers

- [Provider and endpoint configuration](provider-configuration.md)
- [Built-in connection presets](provider-presets.md)
- [Local template files and update rules](provider-templates.md)
- [Model protocols and request routing](provider-protocols.md)
- [Responses encoding, streaming, and replay](responses-codec.md)

## Authentication

- [Provider accounts, login, and status](provider-authentication.md)
- [Authorization challenges and callbacks](authorization.md)
- [Credential storage, refresh, and logout](credentials.md)
- [Request authentication and retries](request-authentication.md)
- [Subscription requests and account scope](subscription-authentication.md)

## Extensions

- [Skill discovery and selection](skills.md)
- [MCP connections and tool discovery](mcp.md)
- [Plugin registration and execution](plugins.md)
- [Plugin configuration and credential bindings](plugin-configuration.md)
- [Session goals and stopping conditions](goal-plugin.md)

## Hosts and performance

- [CLI options, JSON results, and exit codes](cli-and-hosts.md)
- [Terminal shortcuts, commands, and preferences](tui.md)
- [Performance workloads and measurements](performance.md)

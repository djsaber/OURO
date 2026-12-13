# OURO documentation

OURO stores sessions, configuration, and files in a local data directory called a home. A workspace is the directory where a session works on files. Commands that use the same home can share history even when they run in different workspaces.

## Get started

[Install OURO and try it offline](../README.md). Run `ouro` for the interactive terminal or `ouro run --print "hello"` for a single response. Use `ouro --version` and `ouro --help` to check the installed command set.

## User guides

- [Start OURO, choose a workspace, and install themes](guides/running.md)
- [Connect a model provider](guides/providers.md)
- [Sign in with a subscription](guides/subscriptions.md)
- [Resume sessions, edit messages, and manage files](guides/sessions.md)
- [Configure settings and prompts](guides/configuration.md)
- [Use project instructions and skills](guides/skills.md)
- [Install and configure plugins](guides/plugins.md)
- [Connect MCP tools](guides/mcp.md)
- [Schedule tasks](guides/automated-tasks.md)
- [Inspect usage and costs](guides/usage.md)
- [Export and restore data](guides/data-transfer.md)

## Technical reference

- [Architecture](architecture/README.md) describes the execution path and ownership of data.
- [Specifications](specs/README.md) define behavior, supported inputs, and failure conditions.
- [Development](development/README.md) covers tests, extensions, and releases.

## Project records

[Release history](../CHANGELOG.md) · [Security reports](../SECURITY.md) · [Plans and archives](plans/README.md)

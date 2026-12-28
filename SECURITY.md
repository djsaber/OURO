# Security policy

Security fixes target the default branch and any release branches explicitly listed as maintained in their release notes. Older snapshots have no separate security support.

## Report a vulnerability

Use the repository's private GitHub Security Advisory form. If it is unavailable, contact a maintainer privately. Keep suspected vulnerabilities out of public issues. Include the affected revision, impact, steps to reproduce, and any proposed mitigation. Replace real credentials and private data with sample values.

Maintainers should acknowledge and assess the report, reproduce the issue, prepare a regression test and fix, and coordinate disclosure once affected users have an upgrade path. Response times depend on maintainer availability.

## Security boundaries

- The [session approval mode](docs/specs/tools-and-interactions.md) governs tool calls. By default, `ask` requires confirmation for changes and unknown effects, `review` sends them to a reviewer, and `full_auto` skips those prompts. Read-only and control tools normally run automatically.
- A tool, plugin or MCP server policy can override those defaults. An applicable `deny` always blocks execution. Otherwise a tool policy takes priority over its group. `allow` skips confirmation across workspaces and `ask` requires it except in `full_auto`. Workflow guards and delegation limits still apply.
- [Unattended operation](docs/specs/automation.md#unattended-execution) automatically declines new requests for human approval and leaves existing waits pending. The AFK preset also selects `full_auto`. Use `--unattended` alone to keep the approval mode unchanged.
- A session workspace sets the default working directory and the base for relative paths. OURO provides no filesystem or network sandbox. Access follows host and service permissions.
- Prefer environment references for credentials. Public responses and CLI output redact inline keys, but local storage holds them in plain text.
- Review the origin and permissions of MCP servers, plugins, skills, and imported resources. Treat model-generated tool arguments as untrusted input.
- Enabled Python plugins run as trusted code. Host service permissions govern calls through those services. Plugins retain direct access to the Python process and operating system.

Give priority to credential disclosure, archive path traversal, unauthorized command execution, resource integrity failures, and corruption across sessions.

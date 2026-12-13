# Security policy

Security fixes target the default branch and any release branches explicitly listed as maintained in their release notes. Older snapshots have no separate security support.

## Report a vulnerability

Use the repository's private GitHub Security Advisory form. If it is unavailable, contact a maintainer privately. Keep suspected vulnerabilities out of public issues. Include the affected revision, impact, steps to reproduce, and any proposed mitigation. Replace real credentials and private data with sample values.

Maintainers should acknowledge and assess the report, reproduce the issue, prepare a regression test and fix, and coordinate disclosure once affected users have an upgrade path. Response times depend on maintainer availability.

## Security boundaries

- The `deny` policy disables a tool. The `approval` policy requires an authorization decision. Automatic approval can resolve eligible requests without a human review.
- A session workspace sets the default working directory and the base for relative paths. OURO provides no filesystem or network sandbox. Access follows host and service permissions.
- Prefer environment references for credentials. Public responses and CLI output redact inline keys, but local storage holds them in plain text.
- Review the origin and permissions of MCP servers, plugins, skills, and imported resources. Treat model-generated tool arguments as untrusted input.
- Enabled Python plugins run as trusted code. Host service permissions govern calls through those services. Plugins retain direct access to the Python process and operating system.

Give priority to credential disclosure, archive path traversal, unauthorized command execution, resource integrity failures, and corruption across sessions.

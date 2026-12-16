# OURO documentation

OURO stores sessions, configuration, and files in a local data directory called a home. A workspace is the directory where a session works on files. Commands that use the same home can share history even when they run in different workspaces.

## Get started

[Install OURO and try it offline](../README.md). Run `ouro` for the interactive terminal or `ouro run --print "hello"` for a single response. Use `ouro --version` and `ouro --help` to check the installed command set.

## User guides

The [user guides](guides/README.md) cover initial setup, provider connections and billing, session management, scheduled work, extensions and data transfer.

## Technical reference

| Question | Where to start |
|---|---|
| Why does OURO work this way? | [Design](design/README.md) explains product decisions, constraints and trade-offs. |
| How does an operation run? | [Architecture](architecture/README.md) traces responsibilities, dependencies and data flow. |
| What behavior can a caller rely on? | [Specifications](specs/README.md) define inputs, defaults, results and failure conditions. |
| How do I make and verify a change? | [Development](development/README.md) covers contributions, tests, extensions and releases. |

## Project records

[Release history](../CHANGELOG.md) · [Security reports](../SECURITY.md) · [Plans and archives](plans/README.md)

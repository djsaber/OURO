# Connect an MCP server

Model Context Protocol (MCP) servers provide tools to the local OURO engine. A stdio server runs a command on your machine. An HTTP server receives requests over the network. Verify the command, destination, and files the server can access before enabling it. Tools require approval by default.

## Add a server

In the terminal, press `Ctrl+P` and open Manage MCPs. Choose the add action, enter a unique display name, and select a transport. Enable automatic startup if the engine should connect in the background. Settings are stored in `config/mcp.json` under the selected home.

The following shell examples use a test home. The local example requires `npx` and may download the package. Replace the remote URL and set `MCP_AUTHORIZATION` to the complete header value, including the authentication scheme.

```bash
ouro mcp set "Filesystem" --home ./.ouro-dev \
  --command npx --arg=-y --arg=@modelcontextprotocol/server-filesystem --arg=. \
  --auto-start

ouro mcp set "Remote MCP" --home ./.ouro-dev \
  --transport http --url https://mcp.example.com/mcp \
  --credential Authorization=env:MCP_AUTHORIZATION --auto-start

ouro mcp list --home ./.ouro-dev
ouro mcp show "Remote MCP" --home ./.ouro-dev --json
ouro mcp check "Remote MCP" --home ./.ouro-dev --json
ouro mcp set "Remote MCP" --name "Remote tools" --home ./.ouro-dev
ouro mcp remove "Remote tools" --home ./.ouro-dev
```

The last two commands demonstrate renaming and removing the remote entry. Names are case-sensitive after trimming. Quote names containing spaces. Use `--arg=VALUE` when a child argument begins with a dash.

## Change settings

`set` updates the matching entry or creates it. Renaming preserves its identity. Repeating an option such as `--arg`, `--env`, `--inherit-env`, `--header`, or `--credential` replaces the corresponding collection. Clear it explicitly with `--clear-args`, `--clear-env`, `--clear-inherit-env`, `--clear-headers`, or `--clear-credentials`.

Credential keys identify child environment variables for stdio and request headers for HTTP or SSE. Prefer `env:` references. An `inline:` value is stored in plain text even though CLI output masks it.

## Check a connection

`mcp check` makes a temporary connection without changing the enabled state. Exit code 2 indicates invalid configuration and 3 indicates connection failure. In Manage MCPs, inspect the status, connect, refresh tools, reconnect, or disconnect. An unavailable server leaves unrelated work usable.

# MCP connections and tool discovery

OURO uses the Model Context Protocol (MCP) to expose tools from local processes and remote servers. The shared engine owns connections for a home. A terminal window subscribes to status and can request configuration changes. A connection failure leaves unrelated runs available.

## Configuration

`config/mcp.json` stores entries under `mcp.servers`. OURO assigns stable internal IDs. Display names must be unique and nonempty after trimming. Name matching is case-sensitive. Renaming preserves the ID and all tool addresses. Public configuration excludes the internal ID and masks inline credentials.

- A stdio entry needs a command and may specify arguments, a working directory, and an environment. Only explicitly allowed environment names are inherited. Credential keys identify child environment variables.
- Streamable HTTP and SSE entries require an HTTP or HTTPS URL. They reject process settings. Public headers and credential references are separate. Credential keys identify headers.
- Timeout, health checks, retry counts, and backoff must meet their configured bounds. `auto_start` defaults to false. Startup connects only enabled entries selected for automatic startup.

The store validates and atomically replaces a complete configuration. Collection updates replace the whole collection. Empty collections clear it. Switching transport clears incompatible fields. A terminal save finishes the configuration transaction before connecting. If reconciliation fails, the engine attempts to restore the affected entry and apply the restored value.

## Connection lifetime

One asynchronous owner per server enters and exits the SDK transport context. Concurrent starts share a result. Startup negotiates capabilities and reads every page of `tools/list`. A successful connection publishes the complete inventory atomically.

An inventory notification wakes the owner. Manual and automatic discovery publish in request order on the current connection. A failed refresh retains the last valid inventory. A disconnect withdraws the server's tools. Health checks, transport loss, and connection errors can trigger bounded exponential backoff. Exhausted retries leave the server in `failed`.

`GET /v1/mcp` returns current status. `GET /v1/mcp/stream` sends status snapshots over SSE and can combine successive changes. Connections continue independently of observers. Shutdown releases sessions, HTTP clients, streams, pipes, and child processes.

## Calls and diagnostics

A registered address combines `<server_id>__<remote_tool_name>`. The remote session receives its original tool name and arguments. Invalid names, duplicate tools, oversized addresses, or invalid schemas prevent publication. Tool permission defaults to approval. Remote annotations cannot grant access. Local processes use host permissions and remote calls use the server's account privileges.

When [PTC](tools-and-interactions.md) is enabled, MCP tools default to programmatic calls. A routing override uses the registered identity `ouro.host/tools/<server_id>__<remote_tool_name>`. Only local configuration can change routing. The directory uses the advertised input and output schemas. Programs may handle a valid error result and continue. A transport or protocol failure stops the program before its next dispatch.

MCP tools default to serial scheduling. A valid `isError=true` response completes the call with an error observation. A disconnected client before send or an explicit rejection proving no execution yields a host failure. Discovery displays a remote `readOnlyHint`. When this hint is the only evidence of read-only behavior, the adapter binds the effect as `unknown` for execution and recovery. A local read-only override can establish that a lost or malformed response had no external effect. Cancellation before dispatch produces `aborted`. After dispatch, losing a result can leave `unknown_outcome`. Reconnection restores service for later calls without replaying the interrupted operation.

`ouro mcp check "Display name"` creates a temporary enabled connection, performs one handshake and discovery without reconnection, and closes it. It reports original remote names and leaves saved settings intact. Invalid configuration exits with code 2 and a failed check with code 3.

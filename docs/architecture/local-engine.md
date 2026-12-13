# Local engine protocol

One process owns the scheduler, live session channels, configured MCP connections and loaded Python plugins for an OURO home. The command `ouro _engine --home <directory>` serves on an ephemeral IPv4 loopback port. Its default idle interval is 30 seconds. `--idle-timeout` sets the interval in seconds and zero selects continuous service.

## Discovery and ownership

The client reads `engine.json` from the selected home and sends an authenticated `GET /health` with a 100 ms deadline. A healthy endpoint returns `{"version":1}`. The endpoint record contains the PID, loopback host, port, start time and a random 256-bit bearer token. The publisher applies an owner-only DACL on Windows or mode 0600 on POSIX before atomically replacing the record.

Clients elect a launcher with `engine.start.lock`. The server holds `engine.lock` for its lifetime. A failed probe leads to another check under the launch lock. Only the process holding the lifetime lock can publish or remove the endpoint. Closing a client releases its subscriptions. The engine finishes queued work independently and exits after a full idle interval without active requests, subscriptions or running work.

## Session operations

All requests carry the endpoint token in the HTTP Authorization header. Request and response bodies use UTF-8 JSON.

| Method and path | Result |
|---|---|
| `POST /v1/sessions` | Create a session. An optional initial input is committed in the same transaction. |
| `GET /v1/sessions/{sid}` | Read session metadata, UI metadata, current state and active modes. |
| `GET /v1/sessions/{sid}/messages` | Read a chronological page. The returned cursor selects the preceding page. |
| `POST /v1/sessions/{sid}/inputs` | Accept input and return its durable receipt. |
| `GET /v1/sessions/{sid}/inputs/{iid}` | Read admission status and the consuming Run ID. |
| `GET /v1/sessions/{sid}/runs/{rid}/result` | Read final output, resources, usage and Run state. |
| `POST /v1/sessions/{sid}/interactions/{cid}/resolve` | Answer the exact pending call using its Run, batch, call and attempt identity. |
| `POST /v1/sessions/{sid}/runs/{rid}/abort` | Signal the active attempt and return the settled Run. |
| `GET /v1/sessions/{sid}/stream` | Subscribe to the current session and subsequent activity via SSE. |

## Stream boundaries

The first SSE frame carries the session snapshot, the latest history page, the active Run and tool states, and the current response buffer. Each subscriber attaches to the channel before the server sends the frame. The event loop then delivers text, reasoning and tool-call fragments directly. A subscriber that exceeds its bounded queue receives a fresh snapshot.

SQLite holds accepted inputs, canonical messages, tool starts, outcomes and Run boundaries. The active response buffer belongs to the Run attempt in memory. Durable tool starts allow recovery to distinguish an unstarted call from a side effect whose outcome is unknown.

The socket tests exercise simultaneous attachment, approval from another client, cancellation, continued execution after the submitting client disconnects, authenticated process discovery and idle shutdown. They trace the SQLite connection while the provider is streaming. [Server tests](../../tests/server/test_engine_server.py)

## Window attachment and session ownership

A conversation window opens its event stream with `view=conversation`. The first event includes a canonical history page, current tool calls, pending inputs and the active model response. The server takes the in-memory state and history at one event-loop boundary. Subsequent text and reasoning fragments reach each window through its live subscription. Resolving an approval uses the run, tool batch, call and attempt identities from that window. Closing a window releases its subscription. A retained client discovers the current endpoint again if a connection attempt encounters a stopped service.

The welcome page reserves a session ID for each draft. Each upload occupies one ordinary file at `OURO_HOME/resources/<session_id>/<resource_id>` from the moment it is prepared. The first accepted input commits the selected references and the session together. Releasing a draft removes its unretained files. Identical uploads in different sessions have independent files. Tools can edit them in place, and subsequent requests and exports read the current bytes.

`GET /v1/sessions/{id}/tree-members` returns the members to display in the deletion prompt. The confirming client sends those identities to `POST /v1/sessions/{id}/trash`. The engine stops active runs and acquires each session in stable order. The SQLite writer recomputes membership and publishes the recovery record in a transaction. A changed member set returns HTTP 409 with the code `tree_changed`. A successful publication sends a removal event to attached windows. Catalog selection includes ordinary branches in addition to descendants and side conversations.

Session execution settings and catalog metadata have separate field sets. `SessionLedgerPort.update_metadata` accepts either set or both together. `SessionLedgerPort.trash_tree` owns the final membership comparison, recovery copy and removal.

The terminal tests render live text and reasoning in independent Textual applications, approve and cancel across windows, and observe the completed canonical response. [Terminal window tests](../../tests/tui/test_shared_engine_window.py)

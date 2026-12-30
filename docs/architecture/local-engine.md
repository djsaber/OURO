# Local engine and session continuity

One process owns the scheduler, live session channels, configured MCP connections and loaded Python plugins for an OURO home. The command `ouro _engine --home <directory>` serves on an ephemeral IPv4 loopback port. Its default idle interval is 30 seconds. `--idle-timeout` sets the interval in seconds and zero selects continuous service.

A client can close a conversation while a run continues in the shared engine. A process restart has a different recovery boundary. The next engine reads the session, run and tool facts committed to SQLite and decides what can resume.

## Engine discovery and startup

The client reads `engine.json` from the selected home and sends an authenticated `GET /health` with a 100 ms deadline. A healthy endpoint returns `{"ok":true}`. The endpoint record contains the PID, loopback host, port, start time and a random 256-bit bearer token. The publisher applies an owner-only DACL on Windows or mode 0600 on POSIX before atomically replacing the record.

Clients elect a launcher with `engine.start.lock`. The server holds `engine.lock` for its lifetime. A failed probe leads to another check under the launch lock. Only the process holding the lifetime lock can publish or remove the endpoint. Closing a client releases its subscriptions. The engine finishes queued work independently and exits after a full idle interval without active requests, subscriptions or running work.

A terminal window starts discovery after its first feedback frame. On a cold start the engine process initializes while the window imports Textual. The window awaits the connection in its startup worker, where it can report a failure or handle cancellation.

The plugin host reports disabled owners as it loads the enabled packages. Recovery selects sessions with modes belonging to those owners, including archived sessions. It collects the matching IDs before releasing modes because each release changes the set of matches. Queue recovery still runs after mode cleanup.

## Session operations

All requests carry the endpoint token in the HTTP Authorization header. Request and response bodies use UTF-8 JSON.

| Method and path | Result |
|---|---|
| `POST /v1/sessions` | Create a session. An optional initial input is committed in the same transaction. |
| `GET /v1/sessions?related_to={sid}` | List the other members of the main and side group. |
| `POST /v1/sessions/{sid}/fork` | Use `{"kind":"side"}` to create a side under the owning main conversation. |
| `GET /v1/sessions/{sid}` | Read session metadata, UI metadata, current state and active modes. |
| `GET /v1/sessions/{sid}/messages` | Read a chronological page. The returned cursor selects the preceding page. |
| `POST /v1/sessions/{sid}/inputs` | Accept input and return its durable receipt. |
| `GET /v1/sessions/{sid}/inputs/{iid}` | Read admission status and the consuming Run ID. |
| `GET /v1/sessions/{sid}/runs/{rid}/result` | Read final output, resources, usage and Run state. |
| `POST /v1/sessions/{sid}/interactions/{cid}/resolve` | Answer the exact pending call using its Run, batch, call and attempt identity. |
| `POST /v1/sessions/{sid}/runs/{rid}/abort` | Signal the active attempt and return the settled Run. |
| `GET /v1/sessions/{sid}/stream` | Subscribe to the current session and subsequent activity via SSE. |

For example, a side can submit `{"mode":"steer","payload":{"text":"Review this","sessions":[{"session_id":"main"}]}}` to the inputs endpoint. The engine resolves the [preview](model-input.md#cross-session-context) when it consumes the input.

## Session state and ownership

| State | Owner | Lifetime |
|---|---|---|
| Session metadata, history epoch, active run and selected compaction | Session ledger | A committed transaction |
| Queued inputs and their receipts | Session ledger | Admission, claim, cancellation and retry |
| Canonical messages, tool starts and outcomes | Session ledger | History, recovery, inspection and transfer |
| Request header and settlement | Session ledger | The attempted request and its observed result |
| Current capabilities and cancellation signal | Run attempt | One uninterrupted execution scope |
| Text, reasoning and tool fragments | Session event channel | The active response |
| Named media and attachment bytes | Resource store | Until session, draft and recovery ownership are released |

Admission assigns an input identity. Claiming pending inputs binds them to a run and commits their messages. A coalesced pending input carries the latest accepted payload. The scheduler queues sessions that have work. A run attempt takes the session lock and a capability snapshot before executing. It releases the snapshot, buffer and lock when it exits. [Session services](../../ouro/app/sessions/) · [Run attempt](../../ouro/app/execution/attempt.py)

Session execution settings and catalog metadata have separate field sets. `SessionLedgerPort.update_metadata` accepts either set or both together. `SessionLedgerPort.trash_tree` owns the final membership comparison, recovery copy and removal.

The ledger fills a placeholder title from the first eligible user input in the same transaction that publishes its message. Explicit titles retain their origin even when their text matches the placeholder. A title generator reads at most twenty canonical messages. Its write checks the original history epoch, current run ownership and user naming inside the SQLite transaction. Attached windows receive title changes on the session event stream.

## Window attachment and live output

`OuroEngine.observe` assembles conversation and agent views. The engine registers a listener and captures the session state and response buffer in one event-loop operation. A window using `view=conversation` receives a snapshot with the latest history page, pending inputs, run and tool states, and the active response. Subsequent server-sent events deliver text, reasoning and tool-call fragments. A slow subscriber receives a replacement snapshot.

Text and reasoning fragments remain in memory until a model boundary commits an assistant message. An interrupted request retains nonempty partial output and the request facts. A rejected tool frame produces a harness message explaining the correction. [Event channels](../../ouro/app/events/) · [Turn pipeline](../../ouro/app/execution/pipeline.py)

A reply must identify the run, batch, call, attempt and current wait. Closing a window releases its subscription. A retained client discovers the current endpoint again if its connection reaches a stopped service.

## Recovery and history changes

The executor rechecks a tool's current permission before starting an effect. It commits the start and outcome separately. Recovery preserves valid waits and recorded outcomes. A start without either can leave an external effect uncertain, so the engine never retries it automatically. The call, batch and attempt identify the pending interaction and its response. [Tool batch executor](../../ouro/app/execution/tools.py) · [Execution rules](../../ouro/kernel/tool.py)

Session modes carry an owner, activation identity and revision. A release removes pending work owned by the released activation. When the release also cancels a suspended user interaction, the ledger terminates the run, aborts unfinished calls in the batch and clears its active batch identity in one transaction. Ordinary pending inputs keep their own identities. [Mode arbitration](../../ouro/app/extensions/) · [Atomic writes](../../ouro/adapters/sqlite/ledger.py)

Truncating history advances the epoch and settles the suspended execution whose continuation depended on the removed history. A fork creates its own session history and ownership of the referenced media. A delegation retains its accepted definition, parent, idempotency key, budget and authority. A child checks its allowed tools against the current catalog before executing them. Terminal child results and their delivery are recoverable through the delegation store. [History](../../ouro/adapters/sqlite/history.py) · [Agent recovery](../../ouro/app/agents/recovery.py)

## Storage boundaries

The [storage ports](../../ouro/kernel/ports/storage.py) describe the operations available to the engine. The SQLite adapter maps them to short transactions. A session lock covers the attempt, including waits for external I/O.

| Port | Operations |
|---|---|
| SessionLedgerPort | Create and edit sessions, enqueue and cancel inputs, reserve or settle runs, commit turns and batches, compare and change modes, truncate history and recycle confirmed trees. |
| SessionQueryPort | Read session heads, catalog rows, message pages, receipts, active batches, runs, run results and compactions. Export and import session bundles. |
| ToolHistoryPort | Read ordered calls and observations with `list_calls`, optionally restricted to a parent. Resolve resource ownership and size for a specific attempt with `outcome_resources`. |
| ContextQueryPort | Read the compaction boundary, message history, mode stamps, run and latest request for context preparation and inspection. |
| DelegationStorePort | Freeze child authority, enforce root-scoped request idempotency, record relation revisions, copy files into the receiving session and identify undelivered results. |
| TaskStorePort | Save schedules, claim occurrences, read execution history and settle the exact claimed execution. |
| UsageLedgerPort | Record measured usage and adjustments, read audit history and query run, tree and period consumption. |
| ResourceStorePort | Store, list and open session-owned resources. |

## Transfer and removal

A session archive carries the complete selected delegation tree, its historical mode state, request and tool facts and verified resource bytes. A selection can identify a child. Import resolves the tree and applies its collision policy transactionally. Only accepted trees produce notices about external files, model routes or capabilities. [Archive adapter](../../ouro/adapters/sqlite/archive.py) · [Host transfer service](../../ouro/transfer/service.py)

`GET /v1/sessions/{id}/tree-members` returns the members to display in the deletion prompt. The confirming client sends those identities to `POST /v1/sessions/{id}/trash`. The engine stops active runs and acquires each session in stable order. The SQLite writer recomputes membership and publishes the recovery record in a transaction. A changed member set returns HTTP 409 with the code `tree_changed`. A successful publication sends a removal event to attached windows. Tree membership includes delegated descendants and side conversations. Ordinary branches remain independent.

The recovery record preserves undecodable stored text. The ledger moves each session’s directory of ordinary files into the tree’s trash record. [Tree recovery](../../ouro/adapters/sqlite/trash.py) · [Storage tests](../../tests/storage/test_trash.py)

## Verification

The socket tests exercise simultaneous attachment, approval from another client, cancellation, continued execution after the submitting client disconnects, authenticated process discovery and idle shutdown. They trace the SQLite connection while the provider is streaming. [Server tests](../../tests/server/test_engine_server.py)

The terminal tests render live text and reasoning in independent Textual applications, approve and cancel across windows, and observe the completed canonical response. [Terminal window tests](../../tests/tui/test_shared_engine_window.py)

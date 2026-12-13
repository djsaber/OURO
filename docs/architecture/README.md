# OURO architecture

Interactive sessions have one execution owner per home. The shared engine accepts input, drives model and tool work, and publishes session activity. A command with a short storage-only operation can open the normalized store directly. The [local engine protocol](local-engine.md) defines the transport and window lifecycle.

## Execution and persistence

| Responsibility | Implementation | Observable contract |
|---|---|---|
| Domain rules | `ouro/kernel/` | Standard-library records and functions describe legal changes to runs, tool calls, modes, tasks and session history. |
| Local infrastructure | [`ouro/local/`](../../ouro/local/) | Home selection, file I/O, permissions, locks and process management isolate operating system interactions. |
| Application services | `ouro/app/` | A run attempt owns its capability snapshot, cancellation scope and stream. Session, task and agent services coordinate persistence and scheduling. |
| Storage | `ouro/adapters/sqlite/` | One `ouro.db` commits canonical facts and indexed metadata. Each session owns ordinary files in `resources/<session_id>/`. |
| Extensions | `ouro/sdk/plugins/`, `ouro/adapters/plugins/` | A registration supplies capabilities, hooks and modes, or engine extensions. Active attempts retain their snapshot until they release it. |
| Assembly | `ouro/bootstrap.py` | Constructs the in-process engine with its providers, managed resources and storage ports. |
| Transport | `ouro/server/` | Authenticates loopback clients, dispatches HTTP requests and sends snapshot-first SSE frames. |
| Presentation | `ouro/cli/`, `ouro/tui/` | Hosts collect user intent and render results. TUI management screens also use the local configuration and administration services. |

A queued input has a stable identity. Claiming it binds that identity to its run and records the input messages atomically. Tool execution records a start before an external effect and a separate outcome on settlement. Cold recovery reads those facts before deciding whether a call can execute. The SQLite schema, resource publication and recovery rules are implemented under the [storage adapter](../../ouro/adapters/sqlite/).

`OuroEngine.observe` assembles conversation and agent views. The event bus registers the listener and captures the active stream buffer in one synchronous operation. Live text and reasoning belong to the active attempt. An attaching window receives the current session state and the in-memory buffer before subsequent deltas. Completion settles the message and model request. Closing a subscription releases its observation of the attempt. The [socket tests](../../tests/server/test_engine_server.py) and [terminal window tests](../../tests/tui/test_shared_engine_window.py) exercise these operations through independent clients.

A file upload has a stable identity and a single local path. Tools use that path under their usual permissions. Each model request reads current bytes, branches own independent files, and ZIP transfer computes and verifies the size and SHA-256 digest of each selected file.

## Implementation details

- [Source map by operation](code-organization.md)
- [Session continuity and recovery](session-continuity.md)
- [Provider authentication](authentication.md)
- [File input and model content](file-input.md)
- [Tool outcomes and provider input](tool-results.md)
- [Terminal rendering and input](tui-rendering.md)

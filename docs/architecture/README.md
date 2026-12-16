# OURO architecture

Architecture documents explain how OURO implements an operation. Use them to locate the component that owns a decision, follow data across boundaries and identify which state survives a restart.

## Architecture by subsystem

- [Source map by operation](code-organization.md)
- [Local engine and session continuity](local-engine.md)
- [Model input and tool results](model-input.md)
- [Provider authentication](authentication.md)
- [Terminal rendering and input](tui-rendering.md)

## Execution and persistence

Interactive sessions have one execution owner per home. The shared engine accepts input, drives model and tool work, and publishes session activity. A command with a short storage-only operation can open the normalized store directly.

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

## Writing an architecture document

Trace one operation from its entry point to its observable result. Name the owners of rules, state and external effects. Explain where control passes between components and where data becomes durable. For work that can pause or fail, show what the next process can recover.

Use source paths and tests to help readers verify boundaries. Include enough context to follow the operation on this page. Keep exhaustive option lists and protocol field tables out of the walkthrough.

## Maintenance

Name pages after the operation or subsystem in lowercase words separated by hyphens. List each page above. When ownership, dependency direction or transaction boundaries change, trace the affected path in the code and check the recovery tests before updating the description.

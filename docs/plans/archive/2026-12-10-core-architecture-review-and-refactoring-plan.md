# Core architecture review and refactoring plan

Reviewed on 2026-12-10 against `f7361e8` (v0.4.12). Archived on 2026-12-12. This record describes the proposed design, rollout, and targets at the time of the review.

## Scope and baseline

The review covered the execution engine, storage, plugins, and local clients. It examined dependencies and 150 recent non-merge commits, including 136 that touched Python production code.

| Measure | Baseline |
|---|---|
| Production source | 629 files and 134,185 lines |
| Core excluding the TUI | About 102,257 lines in 512 files |
| Tests | 521 files and 166,501 lines |
| Files touched per change | Median 10, P90 34, maximum 181 |
| Bidirectional application dependencies | 12 groups |
| Storage interface | 56 methods |
| Plugin implementation | About 20,700 lines |

`RuntimeService` had 2,345 lines and 35 constructor arguments. `AgentService` had 2,475 lines. The application depended on callbacks wired after construction. Two session stores and two task stores repeatedly needed matching changes. A routine plugin callback could require edits in thirteen or fourteen files.

The review identified three recurring costs. One operation often crossed several representations of the same state. Storage implementations duplicated transaction and recovery policy. Windows depended on writing and polling small streaming fragments in SQLite.

## Decisions and tradeoffs

The project was in internal development. The review allowed incompatible internal schema, package, and SDK changes with a fresh development store. This assumption applied to that migration. It gave the team room to remove transitional wrappers and duplicated backends.

The proposed engine would run in process for embedded use. A small loopback service would expose the same use cases to multiple clients. The core would own all active work for a home. The terminal and any future desktop client would own their presentation and interaction state.

## Domain and execution

The design separated session metadata, active state, queued input, messages, and individual runs. Stable IDs would connect those records. A history epoch would invalidate work based on a discarded suffix. Run state would distinguish a resumable wait from completion or termination.

The proposed turn sequence was as follows.

1. Claim accepted input and establish its run in one transaction.
2. Bind capabilities, cancellation, budget, and the selected model to the attempt.
3. Assemble complete message frames, resolve context limits, and prepare the model request.
4. Stream output to observers while collecting a complete response for settlement.
5. Record the request result and usage. Validate tool calls before dispatch.
6. Record starts before external effects and outcomes after settlement. Suspend on an unresolved interaction or child result.
7. Resume from the checkpoint or finish the run. Release the attempt's capability snapshot when work settles.

The driver would control iteration through a narrow context. Recovery would reuse confirmed outcomes. A recorded start without an outcome would require explicit treatment as uncertain. Replaying it automatically could repeat a write.

## Storage

One normalized SQLite database would hold execution facts and indexed metadata. Ordinary files under `resources/` would remain directly usable by tools. Archives would carry the selected files and their integrity data. The review separated five operations by ownership.

- `SessionLedgerPort` would commit inputs, messages, runs, tool batches, and changes to history.
- `SessionQueryPort` would read session state and bounded pages without loading a full aggregate.
- `DelegationStorePort` would preserve parent and child identities, delivery state, and idempotency.
- `TaskStorePort` would separate schedules from claimed occurrences and their results.
- `UsageLedgerPort` would retain original model reports and an audit trail of corrections.

The schema proposal separated mutable metadata from ordered history. A transaction would check the caller's expected state before changing the head. File publication would use staging and recovery because filesystem replacement and SQLite commit have different failure boundaries.

## Plugins

The review consolidated eighteen extension paths into three families. Capabilities would publish tools, skills, and commands. Hooks and modes would govern request context, input, and session behavior. Engine extensions would supply providers, run drivers, compaction strategies, and services.

An attempt would retain the capability snapshot it started with. Replacing an installation would affect new readers without closing resources still in use. Python plugins would run in process. MCP would handle external tool servers.

The built-in context plugin would inject project instructions before a model request. Plan and Goal would express persistent activity as scoped modes. A command could change a mode and submit its associated input together.

## Local clients

The proposed server would advertise its local connection through restricted home metadata. It would authenticate loopback requests, dispatch JSON operations, and deliver server-sent events. It would delegate execution decisions to the in-process engine.

A new observer would receive committed state and the active response buffer before later deltas. Slow observers would resynchronize from snapshots. Disconnecting one window would release its subscription while an explicit abort would target the run. The idle policy would account for subscribers, active work, and scheduled tasks.

## Rollout

1. Stage 0 established behavior checks, performance baselines, and dependency measurements.
2. Stage 1 targeted a standard-library kernel and a single normalized SQLite adapter.
3. Stage 2 targeted the turn pipeline, checkpoint recovery, and in-memory streaming.
4. Stage 3 covered the plugin SDK, built-in extensions, and dependent application services.
5. Stage 4 connected the local service, CLI, and terminal, then retired redundant implementations.

The full redesign of the terminal was outside this review. Each stage called for independent checks of behavior, recovery, and the boundaries it introduced.

## Original evaluation criteria

The plan targeted at most 55,000 core lines and 6,500 plugin lines, including 1,500 for built-ins. It proposed at most 800 lines per core service file, eight constructor arguments, and twelve methods per storage port.

Structural goals included zero application dependency cycles, no post-construction binding, and at most three changed files for a routine hook. The review proposed a median of four and a P90 of ten files for ordinary changes.

The performance goal was immediate attachment to an active stream without per-fragment database writes or polling. The review called for comparison with the Stage 0 workloads, passing behavior tests, clean static checks, and at least 80% coverage. These figures were planning targets.

The complete review, including the provisional SQL and interface sketches, is available in the repository history.

```bash
git show adfd0a6:docs/plans/archive/2026-12-10-core-architecture-review-and-refactoring-plan.md
```

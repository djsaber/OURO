# Session continuity

A client can close a conversation while a run continues in the shared engine. A process restart has a different recovery boundary. The next engine reads the session, run and tool facts committed to SQLite and decides what can resume.

## Durable facts and live state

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

The stream provides a snapshot before subsequent events. An attaching window sees the in-memory response even when the latest database record predates that response. A slow subscriber can resume from a fresh snapshot. Text and reasoning fragments remain in memory until a model boundary commits an assistant message. An interrupted request retains nonempty partial output and the request facts. A rejected tool frame produces a harness message explaining the correction. [Event channels](../../ouro/app/events/) · [Turn pipeline](../../ouro/app/execution/pipeline.py)

The ledger fills a placeholder title from the first eligible user input in the same transaction that publishes its message. Explicit titles retain their origin even when their text matches the placeholder. A title generator reads at most twenty canonical messages. Its write checks the original history epoch, current run ownership and user naming inside the SQLite transaction. Attached windows receive title changes on the session event stream.

## Tools, approvals and modes

The executor rechecks a tool's current permission before starting an effect. It commits the start and outcome separately. During cold recovery, an unstarted call can be considered for execution. A recorded start without an outcome leaves the effect unknown. A durable outcome preserves what the tool actually reported. The call, batch and attempt identify the pending interaction and its response. [Tool batch executor](../../ouro/app/execution/tools.py) · [Execution rules](../../ouro/kernel/tool.py)

Session modes carry an owner, activation identity and revision. A release removes pending work owned by the released activation. When the release also cancels a suspended user interaction, the ledger terminates the run, aborts unfinished calls in the batch and clears its active batch identity in one transaction. Ordinary pending inputs keep their own identities. [Mode arbitration](../../ouro/app/extensions/) · [Atomic writes](../../ouro/adapters/sqlite/ledger.py)

## Context and accounting

A request uses the current capabilities together with canonical history, the active summary and any mode contributions. The compaction boundary identifies the last covered message in its epoch. Its record includes the token estimate before compaction, the resulting context metrics and elapsed time. A window can inspect these values before another model request begins. Inspection reads the persisted request and settlement, including a summary request that produced billable usage and failed to yield usable output. Provider usage is keyed to the request and run. Corrections and resets affect billing reports through their audit history. Run budgets and delegation consumption use the original measurements. [Context preparation](../../ouro/app/context/) · [Usage ledger](../../ouro/adapters/sqlite/usage.py)

Truncating history advances the epoch and settles the suspended execution whose continuation depended on the removed history. A fork creates its own session history and ownership of the referenced media. A delegation retains its accepted definition, parent, idempotency key, budget and authority. A child checks its allowed tools against the current catalog before executing them. Terminal child results and their delivery are recoverable through the delegation store. [History](../../ouro/adapters/sqlite/history.py) · [Agent recovery](../../ouro/app/agents/recovery.py)

## Transfer and removal

A session archive carries the complete selected delegation tree, its historical mode state, request and tool facts and verified resource bytes. A selection can identify a child. Import resolves the tree and applies its collision policy transactionally. Only accepted trees produce notices about external files, model routes or capabilities. [Archive adapter](../../ouro/adapters/sqlite/archive.py) · [Host transfer service](../../ouro/transfer/service.py)

A deletion prompt records the member identities the user reviewed. The engine stops active work, acquires the member locks and asks the ledger to publish the recovery record. The database compares membership again inside the writer transaction. On success the engine sends a removal event to open windows. The recovery record preserves undecodable stored text. The ledger moves each session’s directory of ordinary files into the tree’s trash record. [Tree recovery](../../ouro/adapters/sqlite/trash.py) · [Storage tests](../../tests/storage/test_trash.py)

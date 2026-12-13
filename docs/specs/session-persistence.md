# Session persistence

## Storage and ownership

One engine home owns `ouro.db`. SQLite stores sessions, queued inputs and receipts, ordered messages, runs, tool facts, mode activations, delegations, task executions and measured usage. Each operation enters through the corresponding kernel storage port. Callers address records by their domain identities. SQLite foreign keys, uniqueness constraints and write transactions enforce ownership.

Each session owns an ordinary file at `resources/<session_id>/<resource_id>` for each upload. A reference records identity, name, media type, creation time and visibility. Size and content come from the current file. The version 1 ZIP manifest records the length and SHA-256 digest of the bytes streamed at export. Import verifies both before publishing the selected trees.

## Canonical records and projections

A session has a stable ID, execution settings, UI metadata, history epoch, active run, message head, active compaction and current modes. The metadata operation can update either or both metadata groups atomically. A queued input carries its accepted payload, identity and owner. When an input coalesces with a pending item, the replacement payload occupies that item's queue position. Claiming an input commits its receipt, run and user messages together.

Message membership defines transcript order. Keyset pages identify their boundary by sequence. A lookup by message ID is scoped to the session. Messages carry their role, input and turn identity, resource references and presentation metadata. Request headers record the model decision, selected context and media boundary. A committed response identifies the corresponding assistant message. Settlement records measured usage against the request. Inspecting the latest request can retrieve its input explicitly.

In `manifest.messages`, an unchanged, consecutive span of committed messages stores its inclusive endpoints as `message_id` and `through_message_id`. The reader resolves both IDs within the session and expands spans in manifest order. Reordered messages start new spans. Literal messages and projected blocks retain their explicit representation. Each request can be read from its own manifest and session records without replaying earlier requests. Existing single-message entries remain readable without rewriting the database.

While an execution attempt owns the session, it keeps the committed history and extends the last atomic frame when new messages arrive. A change of history epoch or active compaction starts a fresh read. After compaction the reader starts at the covered message ID and prepends the summary. The attempt can reuse token estimates and manifest entries for unchanged closed frames, including a leading summary. The number of messages in those frames identifies where to resume, even when sequence numbers have gaps. The attempt releases this state when it ends.

The catalog projects indexed session data, lineage, active and recent execution, counts and a bounded last-message preview. Read-only queries leave execution and queue state untouched. A session's stored model route remains inspectable independently of provider availability. A damaged catalog entry identifies the affected session and reports the error alongside healthy entries on the same page. Readable titles and subagent identities remain visible. Removing a damaged entry by its confirmed tree membership preserves the original database values in the recycle bin.

Compactions have stable identities and covered message boundaries. The active compaction supplies context for the next decision. Manual compaction preserves the transcript. Withdrawing a suffix selects the nearest retained compaction boundary. Tool results, final responses and delegation delivery refer to the producing run. Actual usage remains attributable to the request that incurred it.

## Tool facts

A tool invocation is identified by session, run, batch, provider call ID and attempt. A provider can reuse a call ID in a different batch. The executor commits the start before entering the tool, records the returned observation and publishes the batch in source order. The frame commit includes any accepted mode changes. A missing observation differs from a tool reporting an error. A framework-generated interruption message preserves that distinction.

Resuming a question or approval checks its call identity, target and current permission. An edited approval applies to its selected call. A late observation for a durable start can be recorded after a run ends. It cannot revive the run, repeat an external operation or replace feedback already published to the model. The tool's structured output does not determine the framework's execution status.

Media returned by a tool is captured at the outcome boundary. A valid inline media URI becomes an owned resource. A remote URI or an undecodable literal retains its original representation. Retry, transcript publication, branch and portable transfer preserve the same observed bytes. A failed transaction leaves the prior start and ownership intact.

## Session titles

An unnamed session displays `New conversation` with the source `placeholder`. An explicitly supplied title has source `fallback` by default, including when its text is `New conversation`. Titles normalize whitespace and contain 1 to 160 Unicode characters.

The first eligible user message supplies a fallback title in the transaction that commits the message. The kernel collapses consecutive whitespace and keeps the first 60 characters. An explicit skill invocation without text supplies `Skill: <name>`. Attachment receipts, uploaded content, reference paths, assistant responses and harness deliveries do not supply titles. An attachment-only conversation keeps its placeholder until a later user message supplies text. An assigned title survives further messages and history withdrawal. A branch inherits the source title and its origin.

A user rename sets the source to `user`. `Sessions.generate_title` accepts an asynchronous generator and reads the first twenty canonical messages or fewer. The generator runs outside a storage transaction. On successful generation, a conditional write assigns the normalized title and the source `generated`. A concurrent user rename takes precedence. If the history epoch changes or a run acquires the session, the result carries `session_title_update_deferred`. Invalid output or a generator exception preserves the current title and reports `session_title_generation_failed`. Applications choose when to request generation. The shared engine publishes successful title changes to attached windows.

## Writes and live output

A turn commits its accepted input, canonical messages and execution state at the corresponding ledger boundaries. Message sequences and the session head advance in the same transaction. A tool start is durable before invocation. An outcome records what the tool returned. Publication joins a completed batch to the corresponding turn.

The engine accumulates text, reasoning and tool fragments in its active stream buffer. A newly attached subscriber receives the buffer in its first snapshot. A model response commits once it completes. On a provider error or cancellation, a nonempty partial response is committed with an incomplete marker. A rejected frame produces a harness correction. Each path settles the request header. If the engine process exits during generation, the next process recovers the durable request and tool facts. Uncommitted fragments lived in the exited process.

## Storage ports

| Port | Operations |
|---|---|
| SessionLedgerPort | Create and edit sessions, enqueue and cancel inputs, reserve or settle runs, commit turns and batches, compare and change modes, truncate history and recycle confirmed trees. |
| SessionQueryPort | Read session heads, catalog rows, message pages, receipts, active batches, runs, run results and compactions. Export and import session bundles. |
| ContextQueryPort | Read the compaction boundary, message history, mode stamps, run and latest request for context preparation and inspection. |
| DelegationStorePort | Freeze child authority, enforce root-scoped request idempotency, record relation revisions, copy files into the receiving session and identify undelivered results. |
| TaskStorePort | Save schedules, claim occurrences, read execution history and settle the exact claimed execution. |
| UsageLedgerPort | Record measured usage and adjustments, read audit history and query run, tree and period consumption. |
| ResourceStorePort | Store, list and open session-owned resources. |

A writer checks the precondition that governs its decision. A history edit checks the selected head and epoch. A mode edit checks the activation and revision. A task claim checks the due occurrence and task revision. A conflicting write leaves the previous committed state in place. Reads and writes use short transactions on the store's connection. The execution attempt owns a session lock across asynchronous calls and releases it at the attempt boundary.

The session stores historical mode boundaries together with the messages they govern. Undo restores the modes and retained input at the selected boundary and increments the epoch. It cancels a suspended run when detaching its active batch. Surviving pending inputs remain paused until an explicit continuation or new submission.

## Execution recovery

Recovery operates on the session's current execution epoch. The shared engine serializes interaction and execution through the session's run attempt. A read-only attachment observes the current state.

A durable batch preserves its question, approval or child wait. A call interrupted after start carries unknown-outcome feedback. An unstarted call in an interrupted batch is aborted. A recorded observation supplies the original result. The engine publishes each receipt in its batch position and retains the separate facts for audit. A recovered observation with an unapplied session change receives `ToolBusinessEffectsNotApplied` feedback. A subsequent explicit continuation uses the last durable driver checkpoint.

A delegated result is reconciled against its parent run and call. A synchronous child resumes its matching parent wait. An asynchronous delivery uses a stable input identity. Reopening the engine retains the existing task execution or delegation claim. A subsequent settlement can deliver an outstanding result exactly once.

## Branches, archives and trash

A branch copies the selected history prefix, referenced resources and the mode state allowed by each mode's branch policy. Copied evidence belongs to the new branch. Side conversations retain their source association. Deleting the original tree must preserve resources still owned by a surviving branch.

A portable archive carries the selected session membership, execution facts and resource bytes. Import stages resource bytes and verifies their digests before taking the database writer lock. It rechecks session conflicts when publishing. Replacement requires a stopped engine and commits a temporary trash ID with the new rows. After a process interruption the next store open uses that ID to keep the committed files or restore the previous directories.

Tree removal first identifies the members that the user is confirming. The engine stops active runs, then the ledger checks the confirmed membership again before sealing the tree. A membership change requires a fresh preview. A file or database failure leaves the active tree intact. The recycle bin retains tree identities, rows and owned resource bytes. Session, catalog and navigation queries immediately reflect the committed removal.

## Verification

The normalized storage suite exercises transactions, keyset pagination, mode conflicts, truncation, crash boundaries, resource ownership, tree recycling and portable imports. The execution suite covers suspended calls and cold recovery. The shared-engine tests attach independent clients while generation is in progress and trace SQLite writes. [Storage tests](../../tests/storage/) · [Execution tests](../../tests/app/) · [Shared engine tests](../../tests/server/)

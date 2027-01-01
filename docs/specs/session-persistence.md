# Session persistence

A home keeps the facts needed to reconstruct a conversation and resume eligible work after an interruption. Each write commits the corresponding identity, state and ownership changes together.

## Storage and ownership

`MessageRecord.content` holds the body. `MessageMeta.references` holds editor references. A standalone harness receipt uses `input_receipt_for` to identify its input. `RunCheckpoint` records typed decision state alongside the driver and program payloads.

One engine home owns `ouro.db`. SQLite stores sessions, queued inputs and receipts, ordered messages, runs, tool facts, mode activations, delegations, task executions and measured usage. Each operation enters through the corresponding kernel storage port. Callers address records by their domain identities. SQLite foreign keys, uniqueness constraints and write transactions enforce ownership.

Each session owns an ordinary file at `resources/<session_id>/<resource_id>/<filename>` for each upload. A reference records identity, filename, media type, creation time and visibility. Size and content come from the current file. Session ZIP export streams each selected file into its own entry and import validates the archive before publishing the selected trees.

SQLite uses application ID 1330991695 and user version 15. Opening a version 14 home adds an empty `session_tool_grants` table in one transaction. Earlier versions remain unsupported. Session transfer uses manifest version 9.

The local table keys each grant by session and registered tool identity and records the full tool binding and resolved base directory. Changing the session workspace clears its grants atomically. A different resolved base cannot use a grant, including when the workspace is relative or unset. Deleting or replacing a session removes its grants. Forks and side conversations start with none.

## Write conflicts

A writer checks the precondition that governs its decision. A history edit checks the selected head and epoch. A mode edit checks the activation and revision. A task claim checks the due occurrence and task revision. A conflicting write leaves the previous committed state in place. Reads and writes use short transactions on the store's connection. The execution attempt owns a session lock across asynchronous calls and releases it at the attempt boundary.

`tool_outcomes.notice` stores the optional public notice alongside the outcome. Command inputs carry the plugin owner and command name separately, so cancellation can target either one command or a retiring owner.

`mode_versions` holds each non-empty mode snapshot. A delivered mode context and its delivery flag commit at the same message boundary. This prevents duplicate delivery after compaction and lets undo restore the prior delivery state. The session points to its current version and each message points to the version in effect just before it. A null pointer means no modes were active. Undo restores the modes and retained input at the selected boundary and increments the epoch. It cancels a suspended run when detaching its active batch. Surviving pending inputs remain paused until an explicit continuation or new submission.

## Canonical records and projections

A session has a stable ID, execution settings, UI metadata, history epoch, active run, message head, active compaction and current modes. The metadata operation can update either or both metadata groups atomically. A queued input carries its accepted payload, identity and owner. When an input coalesces with a pending item, the replacement payload occupies that item's queue position. Claiming an input commits its receipt, run and user messages together.

Each stored message has a positive integer sequence number within its session. This sequence defines transcript order and page boundaries. A lookup by message ID is scoped to the session. Messages carry their role, input and turn identity, resource references and presentation metadata. Request headers record the model decision, selected context and media boundary. A committed response identifies the corresponding assistant message. Settlement records measured usage against the request. Inspecting the latest request can retrieve its input explicitly.

The queue retains the complete accepted payload. When a message repeats the exact input string or a single plain text block, SQLite can omit the duplicate fields in its input metadata. Reads restore them from the same message row. An input changed by a hook keeps its original text separately.

In `manifest.messages`, an unchanged, consecutive span of committed messages stores its inclusive endpoints as `message_id` and `through_message_id`. The reader resolves both IDs within the session and expands spans in manifest order. Reordered messages start new spans. Messages without a history sequence, including the active summary and freshly generated mode context, are stored as literals. Projected blocks retain their explicit representation. Each request can be read from its own manifest and session records without replaying earlier requests.

While an execution attempt owns the session, it keeps the committed history and extends the last atomic frame when new messages arrive. A change of history epoch or active compaction starts a fresh read. After compaction the reader starts at the covered message ID and prepends the summary. The attempt can reuse token estimates and manifest entries for unchanged closed frames, including a leading summary. The number of messages in those frames identifies where to resume, even when sequence numbers have gaps. The attempt releases this state when it ends.

The catalog projects indexed session data, lineage, active and recent execution, counts and a bounded last-message preview. Read-only queries leave execution and queue state untouched. A session's stored model route remains inspectable independently of provider availability. A damaged catalog entry identifies the affected session and reports the error alongside healthy entries on the same page. Readable titles and subagent identities remain visible. Removing a damaged entry by its confirmed tree membership preserves the original database values in the recycle bin.

Compactions have stable identities and covered message boundaries. The active compaction supplies context for the next decision. Manual compaction preserves the transcript. Withdrawing a suffix selects the nearest retained compaction boundary. Tool results, final responses and delegation delivery refer to the producing run. Actual usage remains attributable to the request that incurred it.

## Session titles

An unnamed session displays `New conversation` with the source `placeholder`. An explicitly supplied title has source `fallback` by default, including when its text is `New conversation`. Titles normalize whitespace and contain 1 to 160 Unicode characters.

The first eligible user message supplies a fallback title in the transaction that commits the message. The kernel collapses consecutive whitespace and keeps the first 60 characters. An explicit skill invocation without text supplies `Skill: <name>`. Attachment receipts, uploaded content, reference paths, assistant responses and harness deliveries do not supply titles. An attachment-only conversation keeps its placeholder until a later user message supplies text. An assigned title survives further messages and history withdrawal. A branch inherits the source title and its origin.

A user rename sets the source to `user`. `Sessions.generate_title` accepts an asynchronous generator and reads the first twenty canonical messages or fewer. The generator runs outside a storage transaction. On successful generation, a conditional write assigns the normalized title and the source `generated`. A concurrent user rename takes precedence. If the history epoch changes or a run acquires the session, the result carries `session_title_update_deferred`. Invalid output or a generator exception preserves the current title and reports `session_title_generation_failed`. Applications choose when to request generation. The shared engine publishes successful title changes to attached windows.

## Writes and live output

A turn commits its accepted input, canonical messages and execution state at the corresponding ledger boundaries. Message sequences and the session head advance in the same transaction. A tool start is durable before invocation. An outcome records what the tool returned. Publication joins a completed batch to the corresponding turn.

The engine accumulates text, reasoning and tool fragments in its active stream buffer. A newly attached subscriber receives the buffer in its first snapshot. A model response commits once it completes. On a provider error or cancellation, a nonempty partial response is committed with an incomplete marker. A rejected frame produces a harness correction. Each path settles the request header. If the engine process exits during generation, the next process recovers the durable request and tool facts. Uncommitted fragments lived in the exited process.

## Tool facts

The attempt key is the session, run, batch, call ID and attempt number. Repeated provider IDs in different decisions remain distinct. The engine creates rows only when it enters the group. `interaction_json` contains the public waiting payload. `authority_json` stores the binding, grant, approval and pending answer. `host_json` holds execution and recovery facts. Mode activations come from the submission or program checkpoint. Each new row carries the submission identity. The host adds original arguments on edit, a wait identity and recovery action on suspension, and a reason code and bounded diagnostic on failure. The call's binding records the effective target and trusted effect for recovery. Tool-supplied data cannot override these fields.

The first dispatch durably records `tool_calls.started_at` before invoking the handler. Resuming the same attempt preserves that timestamp. A valid return commits `tool_calls.status=completed` and its `tool_outcomes` row together, including `is_error=true`. A host failure requires a diagnostic and has no business observation. A late observation can only attach to the dispatched attempt that produced it. It cannot change published feedback. New calls start at attempt one. Neither a failed status nor a business error authorizes another attempt.

Media returned by a tool is captured at the outcome boundary. A valid inline media URI becomes an owned resource. A remote URI or an undecodable literal retains its original representation. Recovery, transcript publication, branch and portable transfer preserve the same observed bytes. A failed transaction leaves the prior start and ownership intact.

### Submission and batch progress

For a model submission the original assistant message stores the ordered calls, arguments and group IDs. The checkpoint stores each tool name's admission decision (a binding or a rejection diagnostic) and uses the original request's mode activation snapshot. A Driver submission keeps its ordered calls, group IDs and one activation snapshot in its checkpoint. Recovery preserves rejections even if the tool becomes available later. Older checkpoints with a missing binding retain the generic unknown-tool response.

The original order, binding and group boundaries are frozen. `next_index` is a list position independent of provider index gaps. One run owns at most one active batch. `commit_tool_batch(complete_batch_id=...)` checks that exact batch and closes it atomically with the cursor, tool count, any mode changes and zero or more messages. Each native group publishes receipts with the original turn ID and message-specific mode boundary. The last publication sets `after_tools`. The Driver receives one ordered result set.

### Program checkpoints

An admitted program adds a private checkpoint with its parent ID, frozen bindings, settled step and next mode activations. Each child gets its own batch. Settlement commits effects and progress without a message. An interrupted post-tool hook leaves the observation for audit and stops the program without replaying the callback. Recovery matches original arguments recursively with ordered arrays, unordered object keys and distinct booleans and numbers. An edited approval supplies the actual execution arguments. Replay reuses prior results without dispatching the same calls again.

A committed exclusive decision and any terminal warning survive the interval between closing the child batch and publishing its parent. Takeover or cancellation preserves the warning in the single parent receipt. After publication the default loop resumes from that receipt without loading child outcomes. A custom Driver still receives its own tool results on recovery.

The program checkpoint preserves the parent's original `started_at` across waits and recovery. The parent never occupies a tool slot or the active batch. Publication records the parent's start time, terminal state, successful outcome or failure diagnostic, one receipt and `after_tools` atomically. A timed receipt includes `started_at` and `result.ended_at`. The `program_parent` marker excludes the parent from dispatch counts and late observations. Abandoning a pending program closes the active step and parent in the same transaction.

## Execution recovery

Recovery operates on the session's current execution epoch. The shared engine serializes interaction and execution through the session's run attempt. A read-only attachment observes the current state.

A durable batch preserves questions, approvals and child waits. Recovery matches the active batch to the frozen cursor and loads the committed prefix once. A gap between batches resumes at that cursor. A running call without a trustworthy result uses its original effect evidence. An unstarted row in the active batch is aborted. Completed observations, failed decisions and published receipts remain authoritative.

### Interrupted settlement

Before the first post-tool callback the executor records `settling_batch_id`. Successful publication clears it in the same transaction. A publication exception stops dispatch. Before recording a failure the run engine reads the durable checkpoint once. If that read fails, it stops without writing. Explicit continuation uses the last committed cursor. A marker left by an interrupted settlement suppresses replay of the batch's hooks and session changes. Receipts preserve observed data, error flags and media. `ToolHookOutcomeUnknown` identifies uncertain callback effects. `ToolBusinessEffectsNotApplied` appears only when control changes were skipped.

### Closing pending exchanges

Cancellation, release of the mode owning a wait, termination of a suspended child and actual consumption of replacement input close retained requests in their respective ledger transactions. Pairing uses run, turn and model call ID. Driver receipts do not discharge model calls. The ledger appends only missing receipts, before replacement input. A successful run requires a closed exchange. Pausing, failing, queuing or retracting input and manual compaction preserve the option to continue. For plugin continuation without input, the start transaction checks the latest eligible agent run in the current epoch. It uses the tool checkpoint or checks that run's messages for an open exchange. Pending work resumes in the original run.

A delegated result is reconciled against its parent run and call. A synchronous child resumes its matching parent wait. An asynchronous delivery uses a stable input identity. Reopening the engine retains the existing task execution or delegation claim. A subsequent settlement can deliver an outstanding result exactly once.

## Branches, archives and trash

Ordinary branches reject an open tail. A side branch falls back to the preceding complete exchange. Selecting an intermediate receipt of a completed exchange includes the entire exchange. Compaction frames, input manifest and covered endpoint share the same closed prefix. Truncation rejects a partial exchange. Removing the entire exchange restores its prior mode version and discards progress and waits without generating receipts. External effects survive undo.

A branch copies the selected history prefix, referenced resources and the mode state allowed by each mode's branch policy. Copied evidence belongs to the new branch. Side conversations form one level under the main conversation. Creating a side from a side uses the main conversation as the source. Sides cannot delegate through tools or host operations. An ordinary fork is independent and retains the observations in its copied prefix. Deleting the original tree must preserve resources still owned by a surviving branch.

A portable archive carries the selected session membership, execution facts and resource bytes. Import stages and validates resource entries before taking the database writer lock. It rechecks session conflicts when publishing. Replacement requires a stopped engine and commits a temporary trash ID with the new rows. After a process interruption the next store open uses that ID to keep the committed files or restore the previous directories.

Tree removal first identifies the members that the user is confirming. The engine stops active runs, then the ledger checks the confirmed membership again before sealing the tree. A membership change requires a fresh preview. A file or database failure leaves the active tree intact. The recycle bin retains tree identities, rows and owned resource bytes. Session, catalog and navigation queries immediately reflect the committed removal.

## Verification

The normalized storage suite exercises transactions, keyset pagination, mode conflicts, truncation, crash boundaries, resource ownership, tree recycling and portable imports. The execution suite covers suspended calls and cold recovery. The shared-engine tests attach independent clients while generation is in progress and trace SQLite writes. [Storage tests](../../tests/storage/) · [Execution tests](../../tests/app/) · [Shared engine tests](../../tests/server/)

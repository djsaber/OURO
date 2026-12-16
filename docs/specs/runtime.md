# Session lifecycle and recovery

The engine owns execution. A window can submit input, disconnect after acceptance, and reconnect to the same home to see the result. A session outlives any individual run.

## Identity

- `session_id` identifies a conversation. Its metadata holds the workspace, model route, and reasoning preferences. Its state tracks `idle`, `running`, `suspended`, or `failed`, the active run, and the history epoch.
- `input_id` links admission, queuing, withdrawal, and consumption. A receipt identifies the consuming run. Several inputs can share one run.
- `run_id` identifies execution in a particular history epoch. A run records its origin, driver, budget, checkpoint, and outcome.
- `message_id` identifies a message. Within a session, `seq` orders messages. Input, turn, and run IDs establish provenance.

## Execution and supervision

`OuroEngine` owns the scheduler, worker tasks, extension lifetime and recovery. A session wakeup represents work to inspect. The queue coalesces wakeups and the ledger owns accepted inputs. A worker drives one attempt with a capability snapshot and cancellation scope. A parent waiting on a child yields its worker. Child completion reconciles the parent through the same scheduler. Task settlement links each claimed occurrence to its execution.

1. `create_with_input` commits a session and its first input together. `enqueue` admits input to an existing session. Admission checks attachments. Merged input retains its queue position.
2. The scheduler wakes the session. Under its execution lock, the engine checks the active run, history epoch, and queue state.
3. `start_run` commits the claimed input identities, messages, and run together. A `follow_up` waits for a later run. A `steer` input can join the active driver before its next model request and cannot select a different driver.
4. The turn pipeline prepares context, streams the model response, settles usage, and dispatches tools. The active attempt holds unfinished text in memory.

## Run transitions

| State | Ordinary successors | Meaning |
|---|---|---|
| `queued` | `running`, `terminated` | Waiting for dispatch |
| `running` | `suspended`, `completed`, `terminated` | Driver executing |
| `suspended` | `running`, `terminated` | Requires `suspend_reason` of `approval`, `user_input`, or `child_wait` |
| `completed` | None | Finished normally |
| `terminated` | None | Requires `termination_reason` of `aborted`, `failed`, or `paused` |

Each reason field is valid only in its corresponding state. The CLI projects a suspension as `waiting_approval`, `waiting_user`, or `waiting_child` and a termination as its reason.

## Limits and recovery

A driver receives a `RunDriverContext` and optional `DriverResume`. It can request a model turn, execute a tool batch, suspend, or finish. A positive budget can limit rounds, input tokens, output tokens, or elapsed seconds. The engine checks the next round and cumulative token consumption before each model request. Each tool group checks cancellation, elapsed time and delegation limits before entering or resuming. The final allowed model round can still execute the tools it requested.

A waiting call keeps its batch and attempt identity. Recovery reuses settled results and flags uncertain external effects instead of repeating them. Explicit abort requests cancellation and waits for settlement. A failed or paused agent run can resume from a valid checkpoint after the engine checks the active work and history epoch. A completed run stays closed.

Worker shutdown cancels and joins workers before releasing plugin and storage resources.

## Observe a session

`GET /v1/sessions/{sid}/stream` opens a server-sent event stream. The engine registers the listener and captures the active response buffer in one event-loop operation. The first frame is a `snapshot`. Replace local state with it and append only subsequent deltas.

### Select a view

- Omit `view` to receive the session, up to 100 recent messages, and the active response. Track live text and reasoning by request ID.
- `view=conversation` includes up to 200 recent messages, `summary`, `context_status`, relevant runs, queued input, and compaction information. State, input, and mode changes refresh the snapshot. Text and reasoning arrive incrementally.
- `view=agents` projects the session tree. It omits body deltas and refreshes on changes to relationships or state. Remove invalid nodes when the server reports their removal.

The TUI opts into `view=conversation&reuse_history=true`. A refresh marked `reuse_history` keeps the previous page, message count, recent run ID, compactions and completed runs on that subscription. The active run, history epoch, message head and active compaction must still match. Replace the session, inputs, active run and live stream with the supplied values. Initial, reconnect and queue overflow snapshots always supply a full view.

Every conversation refresh includes the latest `context_status`, even when a request starts or settles without adding a message. A null status clears the previous one. The TUI uses the active summary's metrics until a request references that compaction ID. Request and summary timestamps can coincide.

### Reconnect and page through history

Subscriber queues are bounded. A lagging reader gets a replacement snapshot. Reconnecting starts a new subscription with a fresh snapshot. Committed messages and tool records remain available in SQLite. Uncommitted text exists only in the live attempt.

Use `next_before_seq` to request an earlier page. If `history_epoch` changes, discard pages from the old history. Ignore results for an inactive session or a superseded navigation request.

`GET /v1/sessions/{sid}/messages?view=conversation&before_seq=201&limit=200` returns `history`, the page's `runs` and the session's `compactions` together. The default messages endpoint still returns just the page. When an older engine returns a plain page, the TUI fetches the related records separately.

`GET /v1/sessions/{sid}/resources` lists the session's visible resources. Supply a comma-separated `ids` query parameter to select attachments by ID. Internal resources stay hidden. Match results by ID to restore input order and handle older engines that return the full list.

HTTP replies and event frames use the same JSON encoder. Read UTC timestamps as ISO 8601 values. Both `Z` and `+00:00` denote UTC.

### Coordinate windows

Each window observes the visible conversation and the root agent tree separately. Closing a subscription releases the listener. Stopping work requires an explicit abort.

Approvals and answers identify the run, batch, call, and attempt. If another window resolved the request, use the new state before acting. Tree deletion also checks the confirmed member set. Preview the tree again if it changed.

## Edit or continue history

Recovering queued input and editing committed history have different effects. Neither operation reverses charges, file writes, or other external actions.

### Choose the operation

- `Sessions.cancel_input` withdraws unconsumed input. Committed messages and the history epoch stay unchanged.
- Loading an edit draft makes no persistent change. Submitting the edit removes the original input and its suffix and admits the replacement in one transaction.
- `Sessions.truncate` removes the target message and all later messages. It restores the session modes that preceded the cut.
- `Sessions.fork` copies a prefix into a separate session with independent resources. Each active mode can allow copying, reset its state, or prohibit a fork.

### Validate and commit the cut

The caller supplies the target message ID and the last message ID it observed. The storage transaction rejects a changed head or a running session. A missing target is an error. An attachment receipt immediately preceding its paired user message is removed with that message.

The transaction restores `before_mode_version`, updates the message head, and increments `history_epoch`. It follows `previous_id` to the latest summary whose covered endpoint survives. The media omission boundary cannot extend past the retained history.

Truncation terminates suspended work and batches cut from the session, clears the active run, and cancels input tied to invalid epochs, activations, plugins, or delegations. Retained ordinary inputs keep their order. The queue pauses until continuation or a new submission. A stale approval cannot resolve a new call.

### Continue after an edit

Under the session execution lock, the engine verifies the epoch. Pending input follows normal selection. Otherwise the engine examines the latest run and driver checkpoint for that epoch. Eligible failed or paused agent work can retain its run ID, rounds, and budget. Completed runs remain closed.

A fork or cut that retains user input can start a new run from the retained prefix. Continuation adds no synthetic prompt. A busy session, changed epoch, or lack of eligible input produces an explicit refusal.

## Verification

- [Scheduling and recovery](../../tests/app/test_engine_lifecycle.py)
- [Concurrent engine clients](../../tests/server/test_engine_server.py)

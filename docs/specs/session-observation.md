# Session observation

`GET /v1/sessions/{sid}/stream` opens a server-sent event stream. The engine registers the listener and captures the active response buffer in one event-loop operation. The first frame is a `snapshot`. Replace local state with it and append only subsequent deltas.

## Select a view

- Omit `view` to receive the session, up to 100 recent messages, and the active response. Track live text and reasoning by request ID.
- `view=conversation` includes up to 200 recent messages, `summary`, `context_status`, relevant runs, queued input, and compaction information. State, input, and mode changes refresh the snapshot. Text and reasoning arrive incrementally.
- `view=agents` projects the session tree. It omits body deltas and refreshes on changes to relationships or state. Remove invalid nodes when the server reports their removal.

The TUI opts into `view=conversation&reuse_history=true`. A refresh marked `reuse_history` keeps the previous page, message count, recent run ID, compactions and completed runs on that subscription. The active run, history epoch, message head and active compaction must still match. Replace the session, inputs, active run and live stream with the supplied values. Initial, reconnect and queue overflow snapshots always supply a full view.

Every conversation refresh includes the latest `context_status`, even when a request starts or settles without adding a message. A null status clears the previous one. The TUI uses the active summary's metrics until a request references that compaction ID. Request and summary timestamps can coincide.

## Reconnect and page through history

Subscriber queues are bounded. A lagging reader gets a replacement snapshot. Reconnecting starts a new subscription with a fresh snapshot. Committed messages and tool records remain available in SQLite. Uncommitted text exists only in the live attempt.

Use `next_before_seq` to request an earlier page. If `history_epoch` changes, discard pages from the old history. Ignore results for an inactive session or a superseded navigation request.

`GET /v1/sessions/{sid}/messages?view=conversation&before_seq=201&limit=200` returns `history`, the page's `runs` and the session's `compactions` together. The default messages endpoint still returns just the page. When an older engine returns a plain page, the TUI fetches the related records separately.

HTTP replies and event frames use the same JSON encoder. Read UTC timestamps as ISO 8601 values. Both `Z` and `+00:00` denote UTC.

## Coordinate windows

Each window observes the visible conversation and the root agent tree separately. Closing a subscription releases the listener. Stopping work requires an explicit abort.

Approvals and answers identify the run, batch, call, and attempt. If another window resolved the request, use the new state before acting. Tree deletion also checks the confirmed member set. Preview the tree again if it changed.

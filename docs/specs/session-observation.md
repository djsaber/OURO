# Session observation

`GET /v1/sessions/{sid}/stream` opens a server-sent event stream. The engine registers the listener and captures the active response buffer in one event-loop operation. The first frame is a `snapshot`. Replace local state with it and append only subsequent deltas.

## Select a view

- Omit `view` to receive the session, up to 100 recent messages, and the active response. Track live text and reasoning by request ID.
- `view=conversation` includes up to 200 recent messages, `summary`, `context_status`, relevant runs, queued input, and compaction information. State, input, and mode changes refresh the snapshot. Text and reasoning arrive incrementally.
- `view=agents` projects the session tree. It omits body deltas and refreshes on changes to relationships or state. Remove invalid nodes when the server reports their removal.

## Reconnect and page through history

Subscriber queues are bounded. A lagging reader gets a replacement snapshot. Reconnecting starts a new subscription with a fresh snapshot. Committed messages and tool records remain available in SQLite. Uncommitted text exists only in the live attempt.

Use `next_before_seq` to request an earlier page. If `history_epoch` changes, discard pages from the old history. Ignore results for an inactive session or a superseded navigation request.

## Coordinate windows

Each window observes the visible conversation and the root agent tree separately. Closing a subscription releases the listener. Stopping work requires an explicit abort.

Approvals and answers identify the run, batch, call, and attempt. If another window resolved the request, use the new state before acting. Tree deletion also checks the confirmed member set. Preview the tree again if it changed.

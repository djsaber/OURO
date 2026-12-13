# Editing, truncating, and continuing history

Recovering queued input and editing committed history have different effects. Neither operation reverses charges, file writes, or other external actions.

## Choose the operation

- `Sessions.cancel_input` withdraws unconsumed input. Committed messages and the history epoch stay unchanged.
- Loading an edit draft makes no persistent change. Submitting the edit removes the original input and its suffix and admits the replacement in one transaction.
- `Sessions.truncate` removes the target message and all later messages. It restores the session modes that preceded the cut.
- `Sessions.fork` copies a prefix into a separate session with independent resources. Each active mode can allow copying, reset its state, or prohibit a fork.

## Validate and commit the cut

The caller supplies the target message ID and the last message ID it observed. The storage transaction rejects a changed head or a running session. A missing target is an error. An attachment receipt immediately preceding its paired user message is removed with that message.

The transaction restores `before_mode_version`, updates the message head, and increments `history_epoch`. It follows `previous_id` to the latest summary whose covered endpoint survives. The media omission boundary cannot extend past the retained history.

Truncation terminates suspended work and batches cut from the session, clears the active run, and cancels input tied to invalid epochs, activations, plugins, or delegations. Retained ordinary inputs keep their order. The queue pauses until continuation or a new submission. A stale approval cannot resolve a new call.

## Continue

Under the session execution lock, the engine verifies the epoch. Pending input follows normal selection. Otherwise the engine examines the latest run and driver checkpoint for that epoch. Eligible failed or paused agent work can retain its run ID, rounds, and budget. Completed runs remain closed.

A fork or cut that retains user input can start a new run from the retained prefix. Continuation adds no synthetic prompt. A busy session, changed epoch, or lack of eligible input produces an explicit refusal.

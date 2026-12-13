# File input

An upload creates a session-owned copy. An `@file` reference preserves the original absolute path and any workspace binding. The engine reads that path when consuming the input and records a preview or failure. A different workspace cannot silently redirect a reference. Identical filenames can represent distinct resources.

## Select or paste files

Type `@file` followed by a space at the start of the composer. Type to filter the current directory. Use the arrow keys to move and `Enter` to open a directory or return through `..`. `Space` toggles a file without losing selections in other directories.

`Enter` on a file adds all checked files or the current file if nothing is checked. With no matches, `Enter` adds existing selections or returns the typed text to the draft. `Esc` or removing the initial `@` restores the draft and cursor.

A terminal drop arrives as pasted text. OURO imports paths only if the complete paste resolves to regular files. It recognizes quoted paths and local `file:` URIs. It never expands shell expressions or walks directories. The native Windows clipboard can supply a file list when text is absent.

Path recognition runs first. A single plain-text paste longer than 4,000 Unicode code points becomes a UTF-8 attachment with its original whitespace. Smaller pastes, typing, and menu filters remain text.

## Edit and submit

File and skill elements display as `@name`. Removing or replacing part of an element affects the whole element. Copying its label does not copy its identity. Undo restores text, element order, and references.

Imports return to the initiating draft. A welcome draft reserves a session ID. Acceptance publishes the session and selected resources together. Draft memory can preserve prepared elements across restarts.

A submission accepts up to 16 files and may have an empty body. `Enter` sends a follow-up. `Ctrl+G` steers a running session. A rejection preserves the draft. A failure after acceptance leaves the input in the session. Withdrawing queued input restores the draft by input ID.

## Model visibility

Consumption writes an attachment receipt and an optional user body as one input unit. Editing and compaction keep them together. The receipt identifies uploads. Each request uses the current session copy to supply its path, name, size, and available preview.

Text previews share 8 KiB per submission. Native media must fit the endpoint capabilities and request budget. A file displayed in the composer has not yet been sent to a model.

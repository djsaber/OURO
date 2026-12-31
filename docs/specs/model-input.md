# Model input, files and compaction

A session can retain more history than one model request can carry. Each request includes complete exchanges, a selection of tools and the files its endpoint can accept. Inspect the prepared request with `ouro session context <session_id>`. Adding `--content` can reveal private instructions and file content.

## File input

An upload creates a session-owned copy. An `@file` reference preserves the original absolute path and any workspace binding. The engine reads that path when consuming the input and records a preview or failure. A different workspace cannot silently redirect a reference. Identical filenames can represent distinct resources.

### Select or paste files

Type `@file` followed by a space at the start of the composer. Type to filter the current directory. Use the arrow keys to move and `Enter` to open a directory or return through `..`. `Space` toggles a file without losing selections in other directories.

`Enter` on a file adds all checked files or the current file if nothing is checked. With no matches, `Enter` adds existing selections or returns the typed text to the draft. `Esc` or removing the initial `@` restores the draft and cursor.

A terminal drop arrives as pasted text. OURO imports paths only if the complete paste resolves to regular files. It recognizes quoted paths and local `file:` URIs. It never expands shell expressions or walks directories. The native Windows clipboard can supply a file list when text is absent.

Path recognition runs first. A single plain-text paste longer than 4,000 Unicode code points becomes a UTF-8 attachment with its original whitespace. Smaller pastes, typing, and menu filters remain text.

### Edit and submit

File, skill and session elements display as `@name`. Removing or replacing part of an element affects the whole element. Copying its label does not copy its identity. Undo restores text, element order, and references.

Imports return to the initiating draft. Draft memory can preserve prepared elements across restarts.

A submission accepts up to 16 files and may have an empty body. `Enter` sends a follow-up. `Ctrl+G` steers a running session. A rejection preserves the draft. A failure after acceptance leaves the input in the session. Withdrawing queued input restores the draft by input ID.

## Input references and receipts

Clients submit `text` and structured `attachments`, `skills` and `sessions`. Each selection carries a text offset and an order for references at the same position. The editor allows up to 16 of each kind. A skill reference supplies a name and may identify a specific package by scope and folder. The engine resolves each distinct package once per submission. Only the engine can create `skill_activation` blocks. The queued input freezes the selected instructions before acceptance.

The committed message keeps editable references in `meta.input` and the actual skill instructions in its content. Generated file previews and conversation notices use `meta.input_receipt_for` to associate them with the accepted input. Readers recognize the original attachment and session receipt keys in existing databases and archives. History edits remove the receipts together with their input. Forks assign matching new input IDs.

## Session references

A user input can carry up to 16 related session references in `sessions`. Each element identifies a session by `session_id`. Its title, text offset and order support editing. Typing a title in ordinary text does not attach the session. The engine validates membership and resolves the title at admission. A main conversation can reference its sides. A side can reference its main conversation and siblings.

You can send a session reference on its own. If the input has only session references and optional whitespace, the final reference receipt owns the input. The engine omits the empty user turn. The transcript shows one numbered input with the selected labels. Editing or forking from that input restores the draft. The replacement history or fork excludes the entire group of receipts. Resubmitting a draft checks related sessions in the destination conversation. An independent fork has a new group, so references to the original group must be removed or replaced before sending.

On consumption the engine records a separate harness preview for each distinct target. The previews share 8,192 characters per input, excluding metadata. They cover newly committed public exchanges. A suitable summary can cover the opening history. Long previews retain the opening and latest outcome with an omission marker. Use `ReadSession` with an explicit range for detail. Unchanged targets yield a pointer. A missing target yields an unavailable record. Later edits or removal of the target leave committed previews intact.

A side receives a metadata-only notice on consuming a user follow-up or steer when its main conversation advances or the observed boundary changes. The notice carries ID, status and a range or revision flag. It is suppressed when the input batch references the main conversation. Internal tool steps and activity in side conversations never trigger notices to the main conversation.

## Resource ownership

Every upload keeps its original filename, including any extensions, at `OURO_HOME/resources/<session_id>/<resource_id>/<filename>`. Each upload gets its own resource directory, so files with the same name can be edited independently. SQLite stores the filename, media type, creation time and internal visibility. The filesystem supplies the current length and content.

The welcome draft reserves a session ID. Uploads under this identity occupy their final paths and have rows in `prepared_resources`. The draft stays outside the session catalog until the first input succeeds. Admission promotes the selected references into `session_resources` in the session creation transaction. Failure leaves the draft available for retry. The host releases prepared resources according to its draft retention policy. For an established session, an expected history epoch prevents a delayed upload from attaching to a different history.

### File access and cleanup

The CLI and terminal accept regular files up to 100 MiB. A successful upload publishes a single file with its ownership record. The initial source path and the session path are independent. Listing and exporting a resource use its current filesystem state. Opening a resource by ID requires the owning session. Read, Edit, Write, Shell, MCP and plugin tools use normal filesystem paths and the same authorization rules as for other files.

Explicit removal requires an idle session and an unused resource. Message references, pending or held inputs and retained tool outcomes keep their files alive. Removing a resource deletes the file and its resource directory if empty. Recycling a tree moves its session directories under `trash/sessions/<trash_id>/resources/` and retains its database records. Rollback restores the directories to their owners. A branch or delegated session receives its own files at creation or delivery. Editing or recycling the source leaves each recipient's bytes intact.

### Captured media and transfer

Captured workspace media and inline tool observations become session-owned internal files with the corresponding durable message or outcome. They participate in transfer, branching and reference checks. A retry of outcome persistence uses the observed result. The attachment picker lists user uploads.

ZIP export writes one entry per selected resource. Import validates each entry before publication. Ordinary reads and single-file exports use the file directly.

## Prepare a request

A `PreparedRequest` contains a request header, system prompt, message frames, and tool definitions. The header identifies the request and model route. The prompt incorporates project instructions, the skill catalog, active modes, and request hooks. Mode contributions carry activation and revision information.

The active summary precedes retained messages. A frame keeps related messages together, including tool calls and results. The media projection checks endpoint capabilities and omission boundaries and reads files from the owning session. The capability snapshot supplies the tool catalog. Calling a tool requires a separate permission check.

### Model visibility

Consumption writes an attachment receipt and an optional user body as one input unit. Editing and compaction keep them together. The receipt identifies uploads. Each request uses the current session copy to supply its path, name, size, and available preview.

Text previews share 8 KiB per submission. Native media must fit the endpoint capabilities and the 20 MiB request budget measured in raw bytes. A data URI supplies its MIME type when omitted. Remote HTTP and HTTPS image URLs can omit it and consume no inline byte budget. Unsupported formats and modalities receive an omission message before capacity checks. A file displayed in the composer has not yet been sent to a model.

### Tool visibility

When programmatic tool calling is enabled, the default loop partitions visible tools once after session, delegation and discovery filtering. It keeps native tools and adds `RunCode` only for a nonempty program set. One escaped `<programmatic-tools>` directory follows the stable prompt prefix. The directory and entry count toward the fixed input budget. Overflow blocks the request without truncating the catalog. Custom drivers retain their original names, explicit subsets, `tools=None` behavior and active execution interface.

The directory shortens top-level schema annotations only. Nested schemas and field names such as `title` in `dependentRequired` retain their original meaning.

The private binding map stays with the host. Provider requests, inspection, compaction and activity events exclude it. Summary requests have no synthetic entry. A closed program contributes only its original assistant call and its single parent receipt to Chat Completions, Responses, Anthropic Messages and summary input. Child observations remain in the execution ledger.

## Fit the input

The context window is a positive integer. A configured output limit must be positive and smaller than that window. Input capacity equals the window minus the reserved output. Without a limit, the reserve is zero. The input estimate includes fixed content and selected frames.

Automatic compaction requires `0 < target_ratio < trigger_ratio <= 1`. At the trigger, the builder summarizes an eligible prefix and preserves recent complete frames where possible. Use `ouro session compact <session_id>` to request compaction explicitly.

## Commit a summary

The engine tries the primary strategy and then any configured fallback. `builtin.llm_summary` needs an active run and can incur model charges. Plugin strategies come from the current execution snapshot. Blank summaries are invalid. If the revised request still exceeds capacity, `ContextBlockedError` prevents submission.

The built-in summary request offers no tools. It asks for one `<summary>...</summary>` block preserving the current objective, acceptance criteria, confirmed effects, unresolved failures and remaining work. Tool calls and missing or empty summary blocks fail this strategy.

A `CompactionRecord` stores the session, history epoch, `through_message_id`, summary, `previous_id`, media boundary, trigger, and strategy. The storage transaction checks the epoch and predecessor. The new summary becomes active without deleting original messages. Truncation follows the chain to a summary whose covered endpoint still exists.

## Verification

- [Upload projection and media capacity](../../tests/app/test_media.py)
- [Native tools and subsequent requests](../../tests/app/test_engine_extensions.py)
- [Session ownership and ZIP publication](../../tests/storage/test_archive.py)
- [Resource commands](../../tests/cli/test_resource_commands.py)

# Tools, permissions, and interaction

A tool definition describes its name, arguments, effect, permission mode, and batch behavior. Each call has a `batch_id`, a `tool_call_id`, an `attempt`, and an ordering key `seq`. The engine records the start separately from the outcome so recovery can identify uncertain external effects.

## Permissions

The effective decision is `auto`, `approval`, or `deny`. With `permission_control=tool`, the definition controls the decision. For host-controlled tools, an explicit tool setting overrides the default. A configured denial blocks the call. Otherwise the session selects a mode or uses `inherit` to keep the configured decision. Additional constraints can only narrow access.

An approval applies to the matching call and attempt. Changed arguments must pass validation again. Unattended operation can resolve eligible approvals automatically. It cannot bypass a denial or supply a fabricated human answer.

## Batches and waiting

A tool marked `exclusive` must be the only call in its batch. A mixed batch fails before execution. Eligible calls can run concurrently. Results return in the original sequence.

| Call state | Meaning |
|---|---|
| `ready` | Admitted but not started |
| `running` | Start recorded, outcome pending |
| `waiting_approval` | Requires a decision on this call |
| `waiting_user` | Requires an answer, such as an AskUser response |
| `waiting_child` | Awaits a delegated result |
| `completed`, `failed` | Outcome recorded |
| `aborted`, `unknown_outcome` | Stopped or unable to verify the effect |

A window observes the pending interaction and submits an answer with the matching identity. Unanswered calls keep waiting. A settled call is never executed again during recovery.

## Arguments and built-in tools

The argument model generates the published JSON schema. Integer fields accept exact integral numbers, including `1.0`, and reject booleans, numeric strings, and lossy conversions. Boolean fields accept only booleans. Omitted fields use defaults. Null requires a nullable declaration. Built-in file, search, list, and shell tools reject unknown fields.

- Read returns numbered UTF-8 text, using a one-based offset. Each page contains at most 1,000 lines or 100,000 UTF-8 bytes. A truncated result reports the next offset.
- Write overwrites or appends UTF-8 content and creates missing parent directories. Edit replaces the first literal match by default or all matches when requested.
- TodoList takes the full list each time. An empty array clears the displayed list. Null is invalid. Each result belongs to that call.
- AskUser raises an interaction. SpawnAgent, SendAgentMessage, and InterruptAgent operate on the current delegation catalog.
- The command tool uses the detected shell. On Windows the order is PowerShell 7, Windows PowerShell, then Command Prompt. On POSIX it is Bash, then sh. No supported shell means no command tool.

Relative paths resolve against the session workspace or the process directory when unset. Absolute paths and links follow host filesystem rules. The workspace does not sandbox tools.

## File search

Glob and Grep prefer ripgrep when available at startup. The selected implementation determines the advertised arguments. A runtime failure returns an error without switching backends.

Glob enumerates candidates, counts all matches, and retains the newest requested entries in a bounded heap. Relative path breaks modification-time ties. Native enumeration uses NUL-separated filenames. A partial or timed-out scan cannot report a complete count.

Grep supports file lists, content with line context, and counts. Native search reports ripgrep order and treats exit code 1 as no matches. Native regular expressions do not support lookaround or backreferences. The Python implementation supports paged results and counts matching lines. Its directory scan uses ignore rules from `.rgignore`, `.ignore`, and `.gitignore` in that order.

`exclude_dirs` accepts literal directory names at any depth or relative paths from the search root. It rejects absolute paths and parent traversal. Explicit file arguments bypass directory exclusion. Search skips sensitive files and avoids following links during traversal.

## Images and output limits

ViewImage accepts a local `path` and optional `detail`. The default `high` fits the image inside 2048 by 2048 pixels without enlarging it. `original` preserves resolution. Both apply EXIF orientation. The decoder checks content, regular-file status, a 32 MiB source limit, and a 40-million-pixel frame limit. Animated or multipage files contribute only their first frame.

Validated PNG, JPEG, and WebP can retain their original bytes. Resized, reoriented, GIF, BMP, and TIFF inputs produce static PNG. Invalid files, SVG, and PDF fail. The result contains text, typed image content, and metadata. The terminal displays the path and dimensions.

Result text shares `max_output_chars` across blocks. Media shares a separate `max_output_media_chars` limit, defaulting to 20 Mi characters. An over-limit media block is replaced with an explanation. Model context limits apply separately.

## Cancellation and processes

Shell commands run in a separate process group with a positive finite timeout, defaulting to 30 seconds. Standard output and error drain concurrently. They share a retention budget and report truncation separately. Timeout or abort initiates process-tree cleanup. Pipe shutdown has a bounded wait.

An aborted run cannot establish whether a started tool changed the outside world. Recovery at a tool checkpoint marks unresolved running calls `unknown_outcome` and unstarted ready calls `aborted`. It preserves confirmed outcomes.

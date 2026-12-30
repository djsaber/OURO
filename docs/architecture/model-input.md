# Model input and tool results

The [context builder](../../ouro/app/context/__init__.py) assembles a model request from session history, active modes, tools and files. A canonical message can produce different wire representations as the model route or the session's files change.

## Cross-session context

[Admission](../../ouro/app/sessions/inputs.py) validates related identities. The ledger consumes queued inputs in order within one writer transaction. [Session context](../../ouro/kernel/session_context.py) emits each preview or notice before the optional user body. When the input contains only session references, its final preview carries the original input and message identities. Later inputs in the same batch see the earlier receipts. Editing removes the paired records together.

[Watermarks](../../ouro/kernel/exchange.py) start at the last retained copy of a shared message. Editing away copied history rewinds this boundary, including when the original branch point fell inside a tool exchange. The [SQLite reader](../../ouro/adapters/sqlite/exchange.py) replays observation metadata from active harness and tool-result records after the receiver's compaction boundary. It checks sequence and message identity against the target in the same snapshot. A missing anchor leaves earlier valid evidence usable. A notice advances only the notified boundary. A preview or contiguous read advances both boundaries. No separate cursor needs rollback or branch copying.

Native tool results and the parent receipt of a program carry read observations. Within one program, completed child calls also inform the next read. The [exchange tests](../../tests/app/test_session_exchange.py) exercise delivery across inputs, history changes and tool calls.

## Session files

Each upload is an ordinary editable file at `OURO_HOME/resources/<session_id>/<resource_id>/<filename>`. The resource directory keeps same-name uploads separate. SQLite records the filename alongside the session, resource ID, media type, creation time and visibility. Opening a file uses the filename from the ownership query. The filesystem supplies its current size and content.

### Admission and editing

The terminal reserves a session ID for a welcome draft. A prepared upload already occupies its final path. The first accepted input, its queue position, the session and the selected resource references commit together. Releasing a draft removes the unretained prepared files. Uploads for an existing session can carry the expected history epoch.

`InputFiles` validates ownership and the workspace binding of path references. Consumption commits one attachment receipt and the optional user body as an input batch. The receipt records each upload's identity and preview budget. A workspace reference selected with `@file` is observed at consumption. Its text preview or read failure belongs to the receipt. Captured reference media belongs to the session.

### Ownership and transfer

Branching copies the referenced files into the destination session's directory. An editable fork also copies the files required by its draft. Delegated sessions own their received files. Recycling moves the selected directories into the tree's trash record. Cleanup operates on the owning directory.

The SQLite adapter stages incoming bytes and publishes files with the corresponding rows. ZIP export streams each current file into its own entry. Import stages and validates archive entries before publication. Failed replacement restores the previous directory and rolls back the database transaction.

The [archive tests](../../tests/storage/test_archive.py) cover file transfer and rollback.

## Tool calls and outcomes

A tool call belongs to a run and a batch. Its model-supplied call ID identifies the call within that batch. The execution attempt identifies the start and outcome of a particular invocation. The terminal uses the batch identity when pairing requests and outcomes because models can reuse call IDs in later turns.

### Execution and storage

[Submission](../../ouro/kernel/submission.py) freezes the offered bindings and group boundaries at admission. Its cursor advances when a group commits. The executor can reconstruct skipped receipts from the same checkpoint during recovery.

`ToolBatchExecutor` runs `before_tool_call` transform hooks, validates the final arguments, exposes trusted `file_scope` to guard hooks, evaluates live authorization policy (invoking the configured `ApprovalReviewer` in `review` mode), and rechecks the target, workspace and policy after hooks, review or a wait. [CallAuthorization](../../ouro/kernel/authorization.py) applies those decisions to the proposed call and its pending answer, automatically declining required approvals when unattended mode is active. The executor persists a start before invoking the tool and saves the outcome when it returns. The concurrency limit applies to tool execution. Hooks and reviewers run outside execution slots. Approval, user input and child waits suspend execution with durable state. Cold recovery can distinguish a known outcome from an invocation interrupted after its start. Releasing a session mode settles the affected suspended batch in the same ledger transaction.

The ledger publishes native receipts in call order. Each result records its producer, structured output, error status and resource references. Media bytes belong to the resource store. The canonical message remains available for replay, inspection and terminal presentation.

### Programmatic tool calling

The [RunCode built-in](../../ouro/tools/builtin/run_code.py) defines the program's input schema, supported Python subset and exclusive calling policy. The turn pipeline owns its execution, so the native registry has no direct handler for it. When programmatic tool calling is enabled, the [context builder](../../ouro/app/context/__init__.py) divides visible tools between native calls and a program directory. Only a nonempty directory adds `RunCode` to the default loop's request. Both count toward the input budget. The host keeps the target bindings private. Custom drivers retain their own tool selection and ordered results.

[Bootstrap](../../ouro/bootstrap.py) supplies the [Monty adapter](../../ouro/adapters/monty.py) through the [ProgramRuntime port](../../ouro/kernel/ports/tools.py). Each execution or reconstruction owns an isolated worker. The [program coordinator](../../ouro/app/execution/programmatic.py) passes each tool request to the shared executor. Settlement commits the step and its mode changes without publishing a message. Only then can the worker consume the result.

[ProgramProgress](../../ouro/kernel/program.py) records the settled step, active modes and any committed exclusive decision. The checkpoint retains that decision so a later failure or abort can still report it. A budget pause can precede the first source check. In that case the host validates the source on continuation.

When recovery requires replay, the coordinator starts a fresh worker with the original program and uses the persisted assistant timestamp for its clock and random seed. It compares each request with the corresponding settled step in the ledger and returns the recorded outcome to the worker. A mismatch stops execution. The ledger publishes one receipt for `RunCode`. Intermediate outcomes remain in storage and stay out of subsequent model requests.

## Request preparation

`ContextBuilder` resolves the provider once per model decision. Media selection, the input budget and streaming use that instance. `PreparedTurn` keeps it in memory alongside the request and the private program directory. A summary request resolves its own provider. A route change during compaction takes effect on the next decision.

The run checkpoint, assistant message and usage record share the provider, endpoint and model reported at completion. If the completion omits a field, OURO uses the value declared for that request. An unknown provider or model falls back to the request route for usage accounting.

A request uses the current capabilities together with canonical history, the active summary and any mode contributions. The compaction boundary identifies the last covered message in its epoch. Its record includes the token estimate before compaction, the resulting context metrics and elapsed time. A window can inspect these values before another model request begins. Inspection reads the persisted request and settlement, including a summary request that produced billable usage and failed to yield usable output. Provider usage is keyed to the request and run. Corrections and resets affect billing reports through their audit history. Run budgets and delegation consumption use the original measurements. [Context preparation](../../ouro/app/context/) · [Usage ledger](../../ouro/adapters/sqlite/usage.py)

`ContextBuilder` calls `project_uploads` for retained receipts. The resulting model input contains the local path, original name, current size and a preview or native media reference. Text previews share an 8 KiB budget per submission. `MediaProjection` checks the endpoint's modalities and encoded capacity, prunes complete historical frames when needed, then reads selected media for the provider. Pending input and unfinished tool exchanges stay together.

Read, Edit, Write, Shell, MCP and plugin tools use ordinary filesystem paths and their usual permissions. After an edit the next request observes the file on disk. The latest request description retains projected text and references to session media. Inspection reads referenced media from the session's file.

## Protocol projection

`ouro/kernel/provider_input.py` supplies message fields and tool definitions to request preparation. `ouro/kernel/dialogue.py` expands results for the selected route. Inspection and estimation share the kernel message projection with the codecs, including skill rendering, delimiter escaping and inline system placement. Providers stream `ProviderStreamEvent` values. Non-interactive callers use `collect_stream` to settle usage and classify the response. Results from a run driver carry their producer identity and enter the model request as tagged context. Model-initiated calls use native protocol call and result representations. Chat Completions can present media as a subsequent attributed message. Responses and Messages encode it using their native representations. The terminal can display the structured result independently of the selected model.

The three codecs share contract tests in `tests/providers/test_tool_contract_projection.py` and `tests/providers/test_tool_result_content.py`. Execution and cold recovery run against the normalized store in `tests/app/` and `tests/storage/`.

# Model context and compaction

A session can retain more history than a single model request can carry. The context builder selects complete exchanges for each request. `ouro session context <session_id>` inspects the request view. Adding `--content` can reveal private instructions and file content.

## Prepare a request

A `PreparedRequest` contains a request header, system prompt, message frames, and tool definitions. The header identifies the request and model route. The prompt incorporates project instructions, the skill catalog, active modes, and request hooks. Mode contributions carry activation and revision information.

The active summary precedes retained messages. A frame keeps related messages together, including tool calls and results. The media projection checks endpoint capabilities and omission boundaries and reads files from the owning session. The capability snapshot supplies the tool catalog. Calling a tool requires a separate permission check.

The ordinary default loop partitions the visible snapshot once after session, delegation and discovery filtering. It keeps native tools and adds `RunCode` only for a nonempty program set. One escaped `<programmatic_tools>` directory follows the stable prompt prefix. The directory and entry count toward the fixed input budget. Overflow blocks the request without truncating the catalog. Custom Drivers retain their original names, explicit subsets, `tools=None` behavior and active execution interface.

The directory shortens top-level schema annotations only. Nested schemas and field names such as `title` in `dependentRequired` retain their original meaning. The host receives the private admission map separately from the prepared request.

The private binding map stays with the host. Neither inspection nor Provider, compaction or activity payloads receive it. Summary requests have no synthetic entry. A closed program contributes only its original assistant call and its single parent receipt to Chat Completions, Responses, Anthropic Messages and summary input. Child observations remain in the execution ledger.

## Fit the input

The context window is a positive integer. A configured output limit must be positive and smaller than that window. Input capacity equals the window minus the reserved output. Without a limit, the reserve is zero. The input estimate includes fixed content and selected frames.

Automatic compaction requires `0 < target_ratio < trigger_ratio <= 1`. At the trigger, the builder summarizes an eligible prefix and preserves recent complete frames where possible. Use `ouro session compact <session_id>` to request compaction explicitly.

## Commit a summary

The engine tries the primary strategy and then any configured fallback. `builtin.llm_summary` needs an active run and can incur model charges. Plugin strategies come from the current execution snapshot. Blank summaries are invalid. If the revised request still exceeds capacity, `ContextBlockedError` prevents submission.

A `CompactionRecord` stores the session, history epoch, `through_message_id`, summary, `previous_id`, media boundary, trigger, and strategy. The storage transaction checks the epoch and predecessor. The new summary becomes active without deleting original messages. Truncation follows the chain to a summary whose covered endpoint still exists.

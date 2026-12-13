# Responses request and stream encoding

The `openai-responses` adapter converts OURO messages into Responses input and converts JSON or streamed output into ordered text, reasoning, tool calls, and usage. The engine owns the conversation history. The adapter supplies enough local context for each request.

## Request content

A request includes local input, `store=false`, and `reasoning.encrypted_content` in the requested output details. It uses no remote conversation, background job, automatic truncation, or `previous_response_id`. Custom request options cannot override these choices or the model, tools, streaming mode, instructions, temperature, and output limit.

The default system prompt goes in `instructions`. With `system_prompt_message_role="developer"`, a nonempty prompt becomes the first developer message instead. Endpoints supporting inline system messages keep their position. Otherwise leading system content joins the fixed instructions. Host notices retain their semantic tags and skill content during projection.

A function tool uses the supplied parameter schema and `strict=false`. The codec preserves optional fields, required keys, and additional-property rules. Each `function_call_output` uses the original tool call ID. A provider item ID cannot substitute for that ID. A missing result reference or nonfinite JSON number fails encoding.

An image-capable endpoint accepts ordered `input_image` blocks for user content and tool results. Text-only results use strings. A mixed result uses a content array. Request preparation can replace unsupported tool media with a description. The codec rejects unsupported roles and media passed directly to it.

## Capabilities and limits

The endpoint must declare tools for tool input and results, image input for images, and structured output for `text.format`. Reasoning controls use the native `reasoning` object.

A positive `max_output_tokens` reserves that much local capacity. An absent or null limit reserves zero. The adapter sends the field only when the service supports it. Subscription routes can therefore produce more output than the local reserve. A connection check retains the endpoint's streaming and limit settings.

## Stream assembly

One `OpenAIResponsesStreamDecoder` owns the state for a single response. The transport supplies complete JSON events. Its timeout applies to each wait for progress. Hiding reasoning in the UI does not make a request eligible for replay once output starts.

- Output text and refusal deltas produce `text_delta`. Readable reasoning and summary deltas produce `reasoning_delta`. Encrypted content stays opaque.
- Function items and argument fragments produce `tool_call_delta`. Tool indexes start at zero and remain consecutive even when other item types intervene.
- A complete text or argument value must agree with the emitted prefix. The decoder emits only the missing suffix.
- The first complete item at each `output_index` wins. A final output snapshot fills gaps. Repeated copies never append metadata or duplicate output. A new delta for a finalized position fails.
- Item identity and type must stay consistent. IDs cannot span positions. All observed items must finish with contiguous indexes. Supported complete types are message, reasoning, and function call.

A `completed` event and a clean stream ending are both required. Recognized lifecycle or output events after a terminal event fail validation. Unknown extension events with a string type are ignored. Incomplete, failed, error, or prematurely closed streams produce no successful completion or continuation. Closing the decoder releases its input iterator and leaves borrowed clients available.

## Tool execution and settlement

After validation, a nonempty output produces one continuation followed by one `done` event with any reported usage. The engine separately evaluates whether the result can advance the run. A refusal, empty output, or reasoning-only response can fail the turn while preserving visible content and reported usage.

The engine rejects incomplete arguments, duplicate JSON keys, nonfinite numbers, and missing or duplicate call IDs before starting a tool batch. Individual tool handlers validate argument shapes and values. Their errors can return as function results.

Input tokens already include cached tokens. Output tokens already include reasoning tokens. Missing usage and cost stay unknown. Protocol diagnostics identify the local check and relevant position without disclosing raw events, arguments, or encrypted items.

## Native continuation

A `ProviderContinuationArtifact` identifies the provider, protocol, and model. Its single version 1 envelope records `format_version`, `scope`, and an ordered array of complete native `items`. Delta text is never used to construct replay items.

An incompatible route or account scope uses ordinary saved messages and tool calls. Compatible replay validates the envelope and checks call IDs, names, parsed arguments, and order against the session. A malformed compatible envelope or conflicting tool frame is an error.

Valid native items replace the corresponding assistant encoding. Tool results are encoded separately. The provider receives the original items, including phase, annotations, and encrypted content, without the OURO envelope. These choices affect the outbound request only.

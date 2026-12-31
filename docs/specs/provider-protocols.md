# Model routing, protocols and replay

A provider type identifies a product. A protocol defines the request and response format. A connection pairs a protocol with an authentication driver and, for managed accounts, a service policy. A model endpoint selects the model and capabilities on that connection.

## Connection selection

`ProviderTypeSpec` lists complete connection combinations. A default, when present, belongs to this set. Creation fills permitted defaults and validates the resulting combination. Stored configurations require explicit product and protocol fields. An absent authentication driver in storage means `static`.

```json
{
  "display_name": "Work Kimi",
  "provider_type": "kimi",
  "protocol": "openai-chat-completions",
  "credential_ref": "env:MOONSHOT_API_KEY",
  "base_url": "https://api.moonshot.ai/v1"
}
```

The `openai` product declares Responses with static authentication and an alternative Chat Completions connection. `openai-codex` requires Responses, the managed browser driver, and its subscription policy. The three OpenCode Go products select Chat Completions, Responses, or Messages with static authentication.

A template supplies its own protocol. An incompatible explicit choice fails before writing. Use `custom` for a different connection. Custom providers require an explicit protocol and use static authentication. Plugin protocol IDs take the form `<plugin_id>/providers/<id>`. A plugin ID may have one or more dot-separated segments. Each segment and provider name starts with a lowercase ASCII letter and continues with lowercase letters, digits, underscores or hyphens. Provider names are limited to 64 characters and exclude `default` and all built-in protocol IDs. Explicitly configured routes take precedence over bare plugin aliases. The internal `faux` protocol is reserved for offline operation and tests.

In the terminal, the custom connection menu selects the protocol and path before the form opens. Existing providers display a read-only protocol. The CLI can create plugin routes. Use `provider update` for individual settings and `provider replace` to change the connection type. Removing an extension leaves saved endpoints intact and makes that protocol unavailable.

## Adapter selection

| Protocol | Default API path | Adapter |
|---|---|---|
| `openai-chat-completions` | `/chat/completions` | `OpenAIChatCompletionsProvider` |
| `openai-responses` | `/responses` | `OpenAIResponsesProvider` |
| `anthropic-messages` | `/v1/messages` | `AnthropicMessagesProvider` |

The protocol selects the adapter. A service policy governs request limits, billing classification, and quota errors. An endpoint can override the base URL and API path. Capability declarations must fit the protocol's encoder. A service may implement a smaller subset.

## Conversation projection

The adapter sends base instructions through the protocol's system instruction field. When `supports_inline_system_messages` is enabled, host notices keep their position as system messages. Attached media uses adjacent user content. Otherwise a notice appears as user content. Messages groups the results of a tool batch in one user turn.

All three built-in network protocols support image input on eligible endpoints. Chat Completions can also encode WAV and MP3 audio and the MP4 `video_url` extension. A configured endpoint must explicitly enable each modality. A plugin provider implements its own encoding.

Readable reasoning stays separate from the assistant answer. Chat Completions can project historical reasoning into a declared text field and preserve native arrays. Responses retains complete output items. Messages retains complete assistant content blocks. Compatible native data replaces the corresponding ordinary encoding. With incompatible data, the session still supplies assistant text, tool calls, and results.

## Token accounting

Cache reads and writes are components of total input. Do not add them twice. A missing usage report remains unknown.

- Responses reads `usage.input_tokens` and `input_tokens_details.cached_tokens` from the response or completion event.
- Chat Completions can receive usage with a finish reason or in a final chunk with empty `choices`. The adapter keeps the latest values by field. Standard `prompt_tokens_details.cached_tokens` takes priority over compatible alternatives such as `prompt_cache_hit_tokens`. A valid cache count is a nonnegative integer no larger than the known input total.
- Messages combines `message_start` and `message_delta` usage. Explicit zero replaces an earlier count. Missing or null fields retain it. At `message_stop`, total input includes ordinary input, cache reads, and cache creation.

## Responses request and stream encoding

The `openai-responses` adapter converts OURO messages into Responses input and converts JSON or streamed output into ordered text, reasoning, tool calls, and usage. The engine owns the conversation history. The adapter supplies enough local context for each request.

### Request content

A request includes local input, `store=false`, and `reasoning.encrypted_content` in the requested output details. It uses no remote conversation, background job, automatic truncation, or `previous_response_id`. Custom request options cannot override these choices or the model, tools, streaming mode, instructions, temperature, and output limit.

The default system prompt goes in `instructions`. With `system_prompt_message_role="developer"`, a nonempty prompt becomes the first developer message instead. Endpoints supporting inline system messages keep their position. Otherwise leading system content joins the fixed instructions. Host notices retain their semantic tags and skill content during projection.

A function tool uses the supplied parameter schema and `strict=false`. The codec preserves optional fields, required keys, and additional-property rules. Each `function_call_output` uses the original tool call ID. A provider item ID cannot substitute for that ID. A missing result reference or nonfinite JSON number fails encoding.

An image-capable endpoint accepts ordered `input_image` blocks for user content and tool results. Text-only results use strings. A mixed result uses a content array. Request preparation can replace unsupported tool media with a description. The codec rejects unsupported roles and media passed directly to it.

### Capabilities and limits

The endpoint must declare tools for tool input and results, image input for images, and structured output for `text.format`. Reasoning controls use the native `reasoning` object.

A positive `max_output_tokens` reserves that much local capacity. An absent or null limit reserves zero. The adapter sends the field only when the service supports it. Subscription routes can therefore produce more output than the local reserve. A connection check retains the endpoint's streaming and limit settings.

### Stream assembly

One `OpenAIResponsesStreamDecoder` owns the state for a single response. The transport supplies complete JSON events. Its timeout applies to each wait for progress. Hiding reasoning in the UI does not make a request eligible for replay once output starts.

- Output text and refusal deltas produce `text_delta`. Readable reasoning and summary deltas produce `reasoning_delta`. Encrypted content stays opaque.
- Function items and argument fragments produce `tool_call_delta`. Tool indexes start at zero and remain consecutive even when other item types intervene.
- A complete text or argument value must agree with the emitted prefix. The decoder emits only the missing suffix.
- The first complete item at each `output_index` wins. A final output snapshot fills gaps. Repeated copies never append metadata or duplicate output. A new delta for a finalized position fails.
- Item identity and type must stay consistent. IDs cannot span positions. All observed items must finish with contiguous indexes. Supported complete types are message, reasoning, and function call.

A `completed` event and a clean stream ending are both required. Recognized lifecycle or output events after a terminal event fail validation. Unknown extension events with a string type are ignored. Incomplete, failed, error, or prematurely closed streams produce no successful completion or continuation. Closing the decoder releases its input iterator and leaves borrowed clients available.

### Tool execution and settlement

After validation, a nonempty output produces one continuation followed by one `done` event with any reported usage. The engine separately evaluates whether the result can advance the run. A refusal, empty output, or reasoning-only response can fail the turn while preserving visible content and reported usage.

The engine rejects incomplete arguments, duplicate JSON keys, nonfinite numbers, and missing or duplicate call IDs before starting a tool batch. Individual tool handlers validate argument shapes and values. Their errors can return as function results.

Input tokens already include cached tokens. Output tokens already include reasoning tokens. Missing usage and cost stay unknown. Protocol diagnostics identify the local check and relevant position without disclosing raw events, arguments, or encrypted items.

### Native continuation

A `ProviderContinuationArtifact` identifies the provider, protocol, and model. Its envelope records `scope` and an ordered array of complete native `items`. Delta text is never used to construct replay items.

An incompatible route or account scope uses ordinary saved messages and tool calls. Compatible replay validates the envelope and checks call IDs, names, parsed arguments, and order against the session. A malformed compatible envelope or conflicting tool frame is an error.

Valid native items replace the corresponding assistant encoding. Tool results are encoded separately. The provider receives the original items, including phase, annotations, and encrypted content, without the OURO envelope. These choices affect the outbound request only.

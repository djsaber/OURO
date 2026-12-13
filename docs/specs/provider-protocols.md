# Model protocols and routing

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

A template supplies its own protocol. An incompatible explicit choice fails before writing. Use `custom` for a different connection. Custom providers require an explicit protocol and use static authentication. Plugin protocol IDs take the form `<plugin_id>/providers/<id>`. The internal `faux` protocol is reserved for offline operation and tests.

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

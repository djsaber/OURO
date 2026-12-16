# Providers, templates and endpoints

A provider defines a connection and its defaults. An endpoint defines a model on that connection. OURO identifies each by a generated ID. Display names can repeat. A stored model route uses `provider_id/endpoint_id`.

## Choose a preset

A preset supplies a connection, credential hint, model catalog, and endpoint defaults. Inspect the catalog for the selected home before creating a provider.

```bash
ouro provider templates
ouro provider templates openai --json
ouro provider templates anthropic --json
```

Template metadata describes the local configuration. It cannot establish model availability, pricing, or account permissions. Check the base URL and credential binding before sending data. The environment variable name in a template is a suggestion.

`openai` uses static API credentials. `openai-codex` uses managed browser login and a subscription service policy. Both can use Responses. A subscription request may reserve output locally without sending a server limit.

OpenCode Go has three templates. Choose `opencode-go` for Chat Completions, `opencode-go-responses` for Responses, or `opencode-go-messages` for Messages. Each supplies the corresponding endpoint path and session headers.

Inspect each endpoint's declared image, audio, video, and reasoning controls. The protocol and service must both accept the data. OURO resolves context headers when the request starts.

## Local template catalog

OURO keeps a local catalog at `config/provider-templates.json` in each home. Shipped definitions and revision metadata live in `ouro/config/provider_templates/`. Catalog edits affect future creation. They do not verify remote access. An existing provider retains its settings until edited or reset.

### File format

The catalog maps `template_id` to a template. The following abbreviated example illustrates schema version 7. Its endpoint list and fingerprint are illustrative.

```json
{
  "schema_version": 7,
  "templates": {
    "openai": {
      "template_id": "openai",
      "display_name": "OpenAI",
      "provider_type": "openai",
      "protocol": "openai-responses",
      "auth_driver": "static",
      "credential_env": "OPENAI_API_KEY",
      "base_url": "https://api.openai.com/v1",
      "default_endpoint": "gpt-6.2-sol",
      "revision": 13,
      "endpoints": [
        {
          "endpoint_id": "gpt-6.2-sol",
          "display_name": "GPT-6.2 Sol",
          "model_id": "gpt-6.2-sol"
        }
      ],
      "meta": {
        "origin": "inline",
        "baseline_revision": 13,
        "baseline_fingerprint": "sha256:…",
        "deprecated": false,
        "enabled": true
      }
    }
  }
}
```

A schema version describes the whole file layout. A template revision describes one shipped definition. The metadata has five fields.

- `origin` identifies a shipped (`inline`) or user-defined (`custom`) entry.
- `baseline_revision` records the most recent shipped revision considered.
- `baseline_fingerprint` records the normalized shipped content against which local changes are detected.
- `deprecated` marks a shipped entry withdrawn from the installed catalog.
- `enabled` is a user preference. A disabled entry stays on disk but is unavailable for creation.

Custom entries have no shipped baseline. The fingerprint excludes template metadata. Normalization treats equivalent representations consistently. Unknown or changed business fields are handled conservatively to preserve local edits.

### Initialization and validation

The first load materializes the shipped definitions, their revisions, and fingerprints. New entries start enabled. The reader checks the root structure, template identity, connection, endpoint collection, and default endpoint. A bad entry produces a diagnostic without discarding valid neighbors.

For an older supported file layout, OURO first copies the original to `provider-templates.backup-v<version>-<unique-id>.json` in the same directory and then builds the current catalog. A failed backup or replacement preserves the original. A newer unsupported schema stays untouched.

Invalid JSON or inaccessible storage causes a diagnostic and an in-memory fallback to the installed definitions. Repair the file at its original path. The loader does not replace an unreadable file with defaults.

### Content updates

Loading a current-format catalog compares entries independently.

- A missing shipped entry is added. Deleting a shipped template by hand therefore does not suppress it. Disable it instead.
- Missing baseline metadata leaves the entry unchanged. Equal or lower shipped revisions require no update.
- For a newer shipped revision, an unchanged entry receives the new definition and baseline. Its enabled flag survives.
- A locally edited entry keeps all its business fields. The loader advances the acknowledged revision and retains the comparison fingerprint. The same revision does not prompt on every load.
- A withdrawn shipped entry remains on disk with its deprecation flag. Reintroduction clears the flag. A new shipped ID that conflicts with a custom entry leaves the custom version in place and issues a warning.

Updates apply to whole entries. A failed write leaves the prior baseline available for retry. Removing a custom entry deletes it permanently.

## Provider instances

### Stored configuration

Each home stores provider instances in `config/providers.json`. The following example shows the shape of a custom connection. The generated IDs are placeholders. The environment variable supplies the secret at request time.

```json
{
  "providers": {
    "default": "provider_<generated>",
    "items": {
      "provider_<generated>": {
        "display_name": "Supplier",
        "provider_type": "custom",
        "protocol": "openai-chat-completions",
        "credential_ref": "env:API_KEY",
        "base_url": "https://example.test/v1",
        "api_path": "/chat/completions",
        "default_endpoint": "endpoint_<generated>",
        "endpoints": {
          "endpoint_<generated>": {
            "display_name": "Chat",
            "model_id": "model-name",
            "reasoning": {
              "capability": {
                "activation": "toggle",
                "supported_efforts": [],
                "default": {"mode": "enabled", "effort": null}
              },
              "profile": {
                "name": "thinking-object-toggle",
                "effort": {
                  "enabled": {"thinking": {"type": "enabled"}},
                  "disabled": {"thinking": {"type": "disabled"}}
                }
              }
            }
          }
        }
      }
    }
  }
}
```

The `providers.items` and `endpoints` collections are objects keyed by ID. Reading rejects unknown fields, array forms, and conflicting identity fields. A missing optional field uses its declared default. Validation errors identify the affected setting. A failed read leaves the original file intact.

### Create, update, and reset

`provider add` creates a built-in supplier and its template endpoints in one write. A custom provider requires an explicit protocol and separate endpoint creation. `provider update` changes selected fields. `provider replace` replaces the configuration and can change the connection type.

An enabled provider with a default endpoint can become the global default. Choose another valid route before disabling or removing it or clearing its default endpoint. An unconfigured home can use the internal Faux implementation for an offline trial. A broken configured route produces an error.

`ouro provider reset <provider_id>` reads the installed built-in template. The provider ID, credential reference, and global selection survive. The saved template mapping restores endpoint IDs even for previously removed endpoints. New template endpoints receive new IDs. Custom endpoints disappear. The template binding and authentication driver must be compatible before the write.

### Credentials and writes

Static connections accept environment, inline, or absent credentials. Managed connections require a reference of type `managed` with a generated credential name. Configuration can load before login. An ordinary update retains the reference, replacement creates a new one, and removal deletes only the configuration. A request override cannot switch managed identity or inject a service policy.

Configuration writes acquire a cross-process lock, validate the complete candidate, and publish it atomically. The default lock wait is 10 seconds. A finite, nonnegative timeout of zero requests an immediate attempt. Encoding or replacement failure leaves the prior configuration available.

## Endpoint behavior

### Resolve a request

Effective values come from protocol defaults, provider settings, endpoint settings, and request overrides, in that order. A later explicit value wins, including zero where valid. Endpoint URLs and paths can override provider defaults.

- `openai-chat-completions` defaults to `/chat/completions`.
- `openai-responses` defaults to `/responses`.
- `anthropic-messages` defaults to `/v1/messages`.
- A plugin route uses `<plugin_id>/providers/<id>` with static authentication. The active plugin supplies a callable that accepts `ModelRequest` and yields `Chunk` events. Disabling it makes the route unavailable and leaves the saved configuration intact.

Built-in adapters are cached by effective connection options. A model selection takes effect on a subsequent request. A request already in progress keeps its resolved route.

### Capacity and media

A configured `max_output_tokens` must be positive and below the context window. An absent or null limit reserves no output capacity. An edit that omits the field keeps the saved value. Use `--max-output-tokens none` to clear it. A service policy can make this a local reserve only. Compaction uses its own summary limit.

`supports_image_input`, `supports_audio_input`, and `supports_video_input` default to false. Each enabled modality must be encodable by the selected protocol. An endpoint declaration also needs to match the service and model.

| Protocol | Image | Audio | Video |
|---|---|---|---|
| Chat Completions | `image_url` | `input_audio` with WAV or MP3 | MP4 through the `video_url` extension |
| Responses | `input_image` | Unsupported | Unsupported |
| Messages | `image` | Unsupported | Unsupported |

Audio data URIs use `audio/wav` or `audio/mpeg`. Video uses a `video/mp4` data URI or a supported HTTP URL. A local path must be read before its content can be sent. Media inputs enable no automatic transcription, transcoding, or output generation.

Request preparation checks message role, format, endpoint capacity, and size. Unsupported historical attachments retain a reference with a reason. Stored originals remain intact. A direct codec call with unsupported content fails.

### Reasoning

A request selects a mode, optional effort, and optional summary preference. The endpoint capability defines valid choices and defaults. Its profile maps combinations to native request fragments. The resolver checks the selection before network access. A rejected remote parameter produces an error without silently changing levels.

`default` uses the configured preference or leaves control to the service. An explicit `enabled` uses the endpoint's default effort when levels are available. An omitted summary inherits the default. `provider_default` omits the summary field. Native `auto` explicitly requests automatic selection.

- `none` emits no control. `always-on` offers no off switch.
- The OpenAI effort presets encode `reasoning_effort` or `reasoning.effort`. They offer minimal, low, medium, high, xhigh, and max. Explicit enablement selects medium. Individual endpoints may restrict these choices.
- Toggle presets use `thinking.type` or `enable_thinking`. Adaptive Messages controls combine `thinking.type` with `output_config.effort`.
- Responses summaries use `reasoning.summary` with auto, concise, or detailed. Messages uses `thinking.display` with summarized or omitted when thinking is enabled.

Profiles cannot replace core model, input, instruction, tool, token limit, or streaming fields. A profile and `request_options` cannot own the same top-level key.

Readable reasoning and native continuation data are independent. Chat Completions can replay text through `reasoning_text_field` set to `reasoning_content` or `reasoning`. Null omits both. Native arrays require a compatible source and declared field. Responses retains complete output items. Messages retains assistant content blocks. Opaque data never becomes display text.

### Request headers

Each provider header has exactly one source.

```json
{
  "headers": {
    "X-Client-Name": {"source": "literal", "value": "ouro"},
    "X-Tenant-ID": {"source": "env", "name": "MODEL_TENANT_ID"},
    "X-Conversation-ID": {"source": "context", "key": "session.id"}
  }
}
```

Header names must be HTTP tokens and are normalized to lowercase. Case-insensitive duplicates fail. Values must be nonempty printable ASCII without surrounding whitespace. Literal values are validated at configuration time. Environment and context values are checked at request time. Sources use exact names without interpolation or script evaluation.

- `session.id` identifies a conversation or compaction. Connection checks get a temporary ID for the whole check.
- `run.id` is available during a run. A manual operation or connection check can lack it.
- `provider.id`, `endpoint.id`, and `model.id` describe the resolved route. An ad hoc model can lack an endpoint.
- `request.purpose` identifies `chat`, `compaction`, `connection_check`, `plugin`, or direct `inference`.
- `request.id` and `plugin.id` identify a standalone plugin request.

A required value missing from the current context fails before sending. A child session uses its own session ID. An ordinary header cannot override transport or authentication fields. Retries reuse resolved application headers and acquire fresh authentication. Public errors omit raw values.

### Transport and timeouts

Built-in HTTP transports use applicable system or environment proxy settings and bypass rules. After a network failure or timeout, a retry may alternate between a proxy and a direct connection. The chosen route is reused for that origin until proxy settings change. An injected HTTP client controls its own routing.

`ProviderConfig.timeout_seconds` defaults to 60 and must be positive and finite. It bounds the wait for progress. For SSE, the first interval includes connection, request transmission, headers, and the first complete JSON event. Each subsequent complete event renews the interval. Comments and partial fragments do not. A nonstreaming request waits for the complete response.

Time spent processing a delivered event does not consume the next wait. A continuously progressing response can outlast the configured timeout. A retry emits `retry_scheduled` before any model output. Hidden reasoning counts as output. Incomplete tool arguments never authorize execution. Completion, failure, cancellation, and explicit close release the active response.

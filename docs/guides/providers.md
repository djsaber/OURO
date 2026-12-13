# Connect a model provider

A provider holds a connection, a protocol, and a credential reference. Each endpoint selects a model and its capabilities. A route is `provider_id/endpoint_id`. OURO generates both IDs, so use the IDs returned by the commands even if display names are unique.

These shell examples use one home, `./.ouro-dev`. Replace bracketed placeholders and example URLs with values from your service. Set credential variables in the environment that runs OURO.

## Create a provider from a template

List the templates and inspect one before creating an instance. The last command selects Anthropic as the default and reads the key from `ANTHROPIC_API_KEY`.

```bash
ouro provider templates --home ./.ouro-dev
ouro provider templates anthropic --json --home ./.ouro-dev
ouro provider add "Anthropic" --type anthropic --api-key-env ANTHROPIC_API_KEY --default --home ./.ouro-dev
ouro provider list --home ./.ouro-dev
ouro provider endpoint list <provider_id> --home ./.ouro-dev
ouro provider check <provider_id> --endpoint <endpoint_id> --home ./.ouro-dev
```

The check may send a billable request. A template supplies endpoints and defaults. An account may have access to only some of those models. For OpenCode Go, choose `opencode-go` for Chat Completions, `opencode-go-responses` for Responses, or `opencode-go-messages` for Messages.

## Configure credentials in the terminal

Open Manage providers from `Ctrl+P`. Select API key and press `Enter`. `Tab` switches between a literal key and an environment reference such as `env:MY_API_KEY`. The editor hides the stored key. Leave the field empty to keep it, or press `Esc` to cancel. Use Authentication for browser login on a managed account.

## Add a custom endpoint

Select the protocol implemented by the server. The built-in choices are `openai-chat-completions`, `openai-responses`, and `anthropic-messages`. An enabled plugin can supply `<plugin_id>/providers/<id>`. A custom provider needs an explicit endpoint.

```bash
ouro provider add "Gateway" --home ./.ouro-dev --type custom --protocol openai-responses --base-url https://models.example.com/v1 --api-key-env GATEWAY_API_KEY
ouro provider endpoint add <provider_id> --home ./.ouro-dev --name "Chat" --model model-name --tools --streaming --default
ouro provider update <provider_id> --home ./.ouro-dev --timeout 90
ouro provider use <provider_id> --home ./.ouro-dev
```

Use `provider update` for individual settings. To change a provider type or protocol, review the whole configuration before using `provider replace`. For an instance created from a built-in template, `provider reset <provider_id>` restores the shipped settings and endpoints, removes custom endpoints, and keeps the provider ID and credential reference.

## Choose reasoning controls

Use `--reasoning-preset` when adding or updating an endpoint. Choose a preset that matches the remote API.

- `none` exposes no controls. `always-on` keeps reasoning enabled without a switch.
- `openai-chat-completions-effort` and `openai-responses-effort` encode effort in the protocol's native field.
- `thinking-toggle` uses `thinking.type`. `enable-thinking-toggle` uses `enable_thinking`.
- `anthropic-messages-adaptive-effort` combines adaptive thinking with `output_config.effort`.

For a Responses endpoint that supports effort, try the following. Use the new endpoint's ID in the run command.

```bash
ouro provider endpoint add <provider_id> --home ./.ouro-dev --name "Custom" --model custom-model --reasoning-preset openai-responses-effort
ouro run --home ./.ouro-dev --provider <provider_id> --endpoint <endpoint_id> --thinking-effort high "Review the implementation"
```

Use `--reasoning-config` or Settings (JSON) to limit supported levels. Chat Completions endpoints can use `--reasoning-text-field reasoning_content`, `reasoning`, or `none` for prior reasoning text. This setting controls replay independently of generation.

In the terminal, type `/model` followed by a space to filter routes. Select one with `/model provider_id/endpoint_id`. The next model request uses the selected route. On the welcome page, the choice applies to the next new session. Use `/thinking` or `Alt+T` to change the session's reasoning preference. An unsupported combination fails before sending a request.

## Enable media input

Set `--image-input`, `--audio-input`, or `--video-input` only if the service accepts that format. The corresponding `--no-...` flags disable each capability.

```bash
ouro provider endpoint add <provider_id> --home ./.ouro-dev --model <audio-model> --audio-input
ouro provider endpoint update <provider_id> <endpoint_id> --home ./.ouro-dev --video-input
```

Audio requires a Chat Completions endpoint that accepts WAV or MP3. MP4 input requires the `video_url` extension. Responses and Messages do not accept audio or video settings. Unsupported files retain a description and path. These flags control input only.

# Connect a model and review usage

A provider holds a connection, a protocol, and a credential reference. Each endpoint selects a model and its capabilities. A route is `provider_id/endpoint_id`. OURO generates both IDs, so use the IDs returned by the commands even if display names are unique.

Choose an API key, a custom gateway or a Codex subscription. Connection checks and model requests can incur charges or consume quota. The shell examples use `./.ouro-dev`. The PowerShell subscription example uses a separate home.

## Use an API key or a custom gateway

Replace placeholders and example URLs with values from your service. Set credential variables in the environment that runs OURO.

### Create a provider from a template

List the templates and inspect one before creating an instance. The example selects Anthropic as the default and reads the key from `ANTHROPIC_API_KEY`.

```bash
ouro provider templates --home ./.ouro-dev
ouro provider templates anthropic --json --home ./.ouro-dev
ouro provider add "Anthropic" --type anthropic --api-key-env ANTHROPIC_API_KEY --default --home ./.ouro-dev
ouro provider list --home ./.ouro-dev
ouro provider endpoint list <provider_id> --home ./.ouro-dev
ouro provider check <provider_id> --endpoint <endpoint_id> --home ./.ouro-dev
```

A template supplies endpoints and defaults. An account may have access to only some of those models. For OpenCode Go, choose `opencode-go` for Chat Completions, `opencode-go-responses` for Responses, or `opencode-go-messages` for Messages.

### Configure credentials in the terminal

Open Manage providers from `Ctrl+P`. Select API key and press `Enter`. `Tab` switches between a literal key and an environment reference such as `env:MY_API_KEY`. The editor hides the stored key. Leave the field empty to keep it, or press `Esc` to cancel. Use Authentication for browser login on a managed account.

### Add a custom endpoint

Select the protocol implemented by the server. The built-in choices are `openai-chat-completions`, `openai-responses`, and `anthropic-messages`. An enabled plugin can supply `<plugin_id>/providers/<id>`. A custom provider needs an explicit endpoint.

```bash
ouro provider add "Gateway" --home ./.ouro-dev --type custom --protocol openai-responses --base-url https://models.example.com/v1 --api-key-env GATEWAY_API_KEY
ouro provider endpoint add <provider_id> --home ./.ouro-dev --name "Chat" --model model-name --tools --streaming --default
ouro provider update <provider_id> --home ./.ouro-dev --timeout 90
ouro provider use <provider_id> --home ./.ouro-dev
```

Use `provider update` for individual settings. To change a provider type or protocol, review the whole configuration before using `provider replace`. For an instance created from a built-in template, `provider reset <provider_id>` restores the shipped settings and endpoints, removes custom endpoints, and keeps the provider ID and credential reference.

## Set endpoint capabilities

Use the IDs for the target provider and endpoint. The commands below use the shell example's home.

### Choose reasoning controls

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

### Enable media input

Set `--image-input`, `--audio-input`, or `--video-input` only if the service accepts that format. The corresponding `--no-...` flags disable each capability.

```bash
ouro provider endpoint add <provider_id> --home ./.ouro-dev --model <audio-model> --audio-input
ouro provider endpoint update <provider_id> <endpoint_id> --home ./.ouro-dev --video-input
```

Audio requires a Chat Completions endpoint that accepts WAV or MP3. MP4 input requires the `video_url` extension. Responses and Messages do not accept audio or video settings. Unsupported files retain a description and path. These flags control input only.

## Sign in with a Codex subscription

The `openai-codex` provider uses browser authorization and the Responses protocol. It stores credentials in restricted files in the selected OURO home. This integration is independent of API key billing. Model availability depends on your account. Device login and structured output are unavailable through this provider.

### Create a provider and sign in

Run this example in PowerShell with `ouro` installed. It uses a separate home under the local application data directory. If the provider already exists there, obtain its ID with `ouro provider list --home "$subscriptionHome" --json` and skip creation.

```powershell
$subscriptionHome = Join-Path $env:LOCALAPPDATA 'OURO-subscription-check'
$subscriptionCreated = ouro provider add "Personal Codex" --type openai-codex --default --home "$subscriptionHome" --json | ConvertFrom-Json
$subscriptionProviderId = $subscriptionCreated.provider.provider_id
ouro provider auth login $subscriptionProviderId --method browser --open-browser --home "$subscriptionHome"
ouro provider auth status $subscriptionProviderId --home "$subscriptionHome" --json
ouro provider check $subscriptionProviderId --home "$subscriptionHome" --json
```

Wait for the terminal to confirm that login succeeded. Status reads local credentials. A ready status alone cannot confirm access to a model. The connection check sends a real request and can consume quota. The browser flow does not require another client's token cache.

### Resume a conversation

```powershell
ouro run "Reply with OURO_OK only." --home "$subscriptionHome" --json
```

Copy `session_id` from the result and replace the placeholder below. Use the same home even after restarting the terminal.

```powershell
ouro run "Repeat your last reply." --session <session_id> --home "$subscriptionHome" --json
```

For interactive use, run `ouro --home "$subscriptionHome"`. Open Manage providers, select Personal Codex, and open Authentication.

OURO refreshes expiring credentials. It can recover once from a 401 before output starts, within the request retry budget. If authorization expires, sign in again. Failed authentication does not switch billing methods. The output limit for this route is a local budgeting value. Actual output can exceed it. Missing per-request cost remains unknown.

### Sign out

```powershell
ouro provider auth logout $subscriptionProviderId --home "$subscriptionHome" --json
ouro provider check $subscriptionProviderId --home "$subscriptionHome" --json
```

The second command should report `authentication_required`. Logout removes local credentials and leaves your browser session open. Unattended jobs with missing credentials fail until you sign in again. Use `/continue` in the affected session if the run is eligible to resume.

## Review token usage and costs

OURO records provider reports for individual model requests in the selected home. Reports cover ordinary turns, compaction, and standalone plugin requests. Local context estimates are excluded. Cached reads and writes are part of input tokens. Total tokens equal input plus output.

### Query the ledger

Select the home that made the requests. For the subscription example, replace `./.ouro-dev` with `"$subscriptionHome"` in PowerShell. Substitute your own IDs, dates and model names.

```bash
ouro usage summary --home ./.ouro-dev
ouro usage summary --home ./.ouro-dev --since 2026-07-01 --until 2026-07-15 --group-by date --json
ouro usage summary --home ./.ouro-dev --group-by billing_mode
ouro usage summary --home ./.ouro-dev --purpose plugin --group-by plugin
ouro usage list --home ./.ouro-dev --purpose compaction --limit 100
ouro usage show <usage_entry_id> --home ./.ouro-dev --json
```

`--until 2026-07-15` includes the entire UTC day. Use a timestamp such as `--until 2026-07-15T12:00:00Z` to stop just before noon UTC. Repeat a filter to match any listed value. Combine filters to narrow results by provider, endpoint, model, session, run, plugin, or purpose.

An estimated cost is in USD. A missing amount is unknown, even for a subscription. A partial total includes only priced requests. Billing mode reflects the original request.

### Correct a report

Inspect the entry and compare it with the provider invoice. Supply a note with each change. A reset affects every matching entry, so first inspect the same filters with `usage list`.

```bash
ouro usage modify <usage_entry_id> --home ./.ouro-dev --input-tokens 1234 --estimated-cost 0.42 --note "Invoice correction"
ouro usage reset --home ./.ouro-dev --model old-model --note "Start a new accounting period" --force
ouro usage audit --home ./.ouro-dev --limit 100 --json
```

Corrections and resets add audit records. Original reports remain available for consumption checks.

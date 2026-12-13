# Sign in with a Codex subscription

The `openai-codex` provider uses browser authorization and the Responses protocol. It stores credentials in restricted files in the selected OURO home. This integration is independent of API key billing. Model availability depends on your account. Device login and structured output are unavailable through this provider.

## Create a provider and sign in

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

## Resume a conversation

```powershell
ouro run "Reply with OURO_OK only." --home "$subscriptionHome" --json
```

Copy `session_id` from the result and replace the placeholder below. Use the same home even after restarting the terminal.

```powershell
ouro run "Repeat your last reply." --session <session_id> --home "$subscriptionHome" --json
```

For interactive use, run `ouro --home "$subscriptionHome"`. Open Manage providers, select Personal Codex, and open Authentication.

OURO refreshes expiring credentials. It can recover once from a 401 before output starts, within the request retry budget. If authorization expires, sign in again. Failed authentication does not switch billing methods. The output limit for this route is a local budgeting value. Actual output can exceed it. Missing per-request cost remains unknown.

## Sign out

```powershell
ouro provider auth logout $subscriptionProviderId --home "$subscriptionHome" --json
ouro provider check $subscriptionProviderId --home "$subscriptionHome" --json
```

The second command should report `authentication_required`. Logout removes local credentials and leaves your browser session open. Unattended jobs with missing credentials fail until you sign in again. Use `/continue` in the affected session if the run is eligible to resume.

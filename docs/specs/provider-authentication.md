# Provider authentication and credential lifecycle

A provider uses either a static credential reference or a managed account. Static keys resolve directly at request time. For a managed account, the host starts a login, an authorization driver obtains a grant and the credential service saves it. Each outbound request acquires credentials for its final destination.

## Account status and sharing

`ProviderAuthService` coordinates local account operations for terminal and command-line clients. Static API keys have no managed login methods.

### Local status

| State | Meaning |
|---|---|
| `static` | Uses direct credential resolution |
| `missing` | No managed record exists |
| `ready` | The active record has no known expiry in the past |
| `refresh_needed` | The record has expired and the driver supports refresh |
| `reauth_required` | Login is required or an expired grant cannot be refreshed |
| `logged_out` | Only the logout record remains |
| `unavailable` | An unreadable record or missing or mismatched driver prevents use |

Status reads local metadata without refreshing, encoding headers, or contacting the model service. A ready status cannot confirm remote access.

### Shared accounts

`credentials` lists safe summaries including unbound records. `bound_provider_ids` describes current references. A damaged record causes an explicit error. `logout` acts through a provider and `forget` acts by credential ID. Both clear the same local material for every provider using it. Neither changes configuration or revokes a remote account.

## Managed login

1. Query `methods(provider_id)` and select a supported method.
2. `begin` captures the connection binding and credential revision. It returns an operation ID and a challenge for the initiating host.
3. `operation` reads an immutable status snapshot. `wait` observes the same operation until it finishes. Neither starts another exchange.
4. After the driver releases its resources, the service verifies the binding and saves the grant. The host reports success only after that write succeeds.

Cancelling a waiter leaves login active. Explicit `cancel` stops unfinished work, waits for cleanup and any admitted write, and returns the actual outcome. Repeated cancellation is safe. Closing the service stops new logins and settles all pending operations, even if cleanup fails for one of them.

Setup has a default timeout of 30 seconds. The service retains up to 64 operations by default. When full, it evicts the oldest finished operation. If all are pending, it refuses another login.

### Authorization drivers

An authorization driver implements one managed login protocol. It starts an attempt, optionally refreshes a grant, and encodes an active record into request headers and a stable account scope. The credential service decides when to save the grant. The host displays the login challenge.

The descriptor supplies a stable driver ID, display name, supported methods, and a finite, nonnegative refresh lead time. The ID `static` is reserved for direct credential resolution. Reject unknown methods before starting an attempt.

A browser challenge carries an HTTPS authorization URL and an expiry. A device challenge carries a verification URI, user code, expiry, and optional complete verification URI. Only the initiating host receives these fields. Keep them out of status snapshots, events, and logs.

### Attempt lifetime

`begin_authorization` owns setup until it returns an attempt. If setup fails or is cancelled, the driver releases any listener and client it opened.

`TaskAuthorizationAttempt` starts one exchange. It converts the absolute expiry to a monotonic deadline and enforces it even without a waiter. Concurrent calls to `wait` share the result. Cancelling one waiter leaves the exchange running.

`cancel` and `close` stop unfinished work and join the same cleanup task. Cleanup has a separate time limit so an expired challenge can still release resources. A successful result becomes available only after cleanup succeeds. A completed grant remains readable after close. Login succeeds once the credential service saves it.

### Commit the grant

The captured binding includes the provider ID, product type, protocol, driver, credential ID, service policy, provider URL and path, and any endpoint that overrides the target. Changing a timeout or switching between models with the same target leaves the binding valid.

The service holds no configuration lock during network activity. To commit, it acquires the credential lock and checks the current binding under the configuration lock. Both locks share one deadline. A removed or replaced provider, changed binding, or conflicting credential revision prevents the write. Cancellation before write admission also prevents a late save.

A missing credential has revision zero. The service saves a complete grant only at the expected revision. Once writing begins, the caller waits for its outcome.

## Credential storage and refresh

Each OURO home owns its managed credentials. The file store provides restricted snapshots, atomic replacement and a cross-process lock per credential.

### Files and visibility

The ID is `cred_` followed by 32 lowercase hexadecimal digits. The store derives `credentials/<credential_id>.json` and a sibling `.lock` file from the ID. Callers supply an ID, never an arbitrary path.

A version 1 record includes the credential and driver IDs, revision, status, and applicable identity, expiry, and secret payload. An active record requires secret material. A logged-out record retains no secret, expiry, or account summary. Public summaries contain only safe metadata. A display name or account ID does not establish entitlement.

Records are plain text protected by filesystem permissions. POSIX directories use mode 0700 and files use 0600. Windows uses a protected access control list for the current process user. The store restricts the empty temporary file before writing secrets, flushes and synchronizes it, then replaces the target atomically. A permission failure prevents writing. A failed replacement preserves the prior file.

### Refresh under the credential lock

Refresh takes the observed revision and rereads the record under the credential lock.

| Observed under the lock | Result |
|---|---|
| Missing, logged out, or marked for reauthorization | Require login |
| Driver mismatch or revision below the expected value | Report a credential conflict |
| Newer active revision | Reuse the newer record |
| Matching active revision | Refresh once and atomically store the complete grant |

A definitive authentication failure marks that revision as requiring login. Timeout, network failure, or a failed local save leaves the prior material intact. If a service rotated a token before a local save failed, login may be necessary. Error messages omit raw payloads and upstream exception text.

### Logout and shutdown

Logout and forget clear material under the same lock. The store advances the revision and retains a `logged_out` record, even for a previously missing credential. This prevents a late revision-zero commit from restoring access. Repeated logout is idempotent. Removing a provider alone leaves the credential intact.

Lock waits are bounded and cancellable. Once the service accepts a refresh, an individual waiter can leave without interrupting the exchange or save. Shutdown stops admission and waits for owned operations and file work to settle.

## Model requests

Each outbound model attempt obtains a single authentication snapshot for its final URL. Headers, credential revision, and account scope come from that snapshot. The request uses the same scope when deciding whether to replay native model state.

### Resolve the destination

Managed authentication checks the final target before reading credentials. The configured target specifies an HTTPS origin and a path subtree. Host and effective port must match exactly, with 443 as the default. A path must equal the configured prefix or descend from it at a slash boundary. For example, `/api-other` is outside `/api`.

User information, fragments, control characters, backslashes, dot segments, and percent-encoded paths are rejected. Model POST requests disable automatic redirects. Both JSON and streaming requests treat a redirect response as an HTTP failure.

Static credentials use a local random binding for replay. Managed scope combines the service identity and the driver's account scope. It excludes token bytes and refresh revisions. A normal refresh therefore preserves compatible replay. A successful logout blocks new acquisitions. An already authorized request can finish unless explicitly aborted.

### Build the headers

The authenticator returns immutable headers. The driver can request a proactive refresh before expiry. The default lead time is 60 seconds. A cached adapter resolves credentials for each attempt.

Ordinary headers are resolved once per call. Retries reuse those values while reacquiring authentication. The default user agent is `ouro/<version>`. A custom header cannot conflict with an authentication header, even with different capitalization. Managed routes reserve authorization, proxy authorization, API key, cookie, and host headers. The transport controls framing, connection, content, and encoding headers.

Errors from custom headers or managed credentials omit sensitive values, raw response bodies, and authentication URLs.

### Retry and report errors

Inference and connection checks share a retry budget across all three built-in protocols. Any model output, including hidden reasoning and partial tool arguments, ends retry eligibility.

- On a first 401 before output, if an attempt remains, reread the failed revision under lock. Reuse a newer record or refresh once. A second 401 or unavailable recovery returns `authentication_required`.
- A 403 returns `access_denied` without refreshing credentials.
- A 429 uses the service policy to distinguish `quota_exhausted` from `rate_limited`. Exhausted quota prevents a short retry.
- Transient failures use bounded backoff. `Retry-After` accepts seconds or an HTTP date. If the required wait exceeds the maximum, report failure instead of retrying early.

The execution pipeline records a safe `error_code` in the run checkpoint. The `run_failed` event and `ouro run --json` expose it. No authentication material belongs in public diagnostics.

### Adapter lifetime

A managed route needs a registered driver, service policy, and credential reference. Adapter creation can precede login. A request without a valid grant fails when acquiring credentials.

The engine caches built-in adapters by effective options. A binding change selects the corresponding adapter on the next lookup. Engine shutdown and standalone checks release adapters before closing the credential service.

## Codex subscriptions

The `openai-codex` product combines managed browser authorization with the Responses protocol. Selecting Responses on a custom API key provider does not grant subscription access.

### OpenAI browser flow

The built-in `openai-codex` driver exposes `browser`. Trusted application setup supplies its client ID. It uses `https://auth.openai.com`, random state, S256 PKCE, and the scopes `openid profile email offline_access`. The host controls browser launch.

The listener binds to `127.0.0.1:1455`. The redirect URI is `http://localhost:1455/auth/callback`. An occupied port fails setup without disturbing the existing listener. The callback must use the expected GET path and a single matching state. Token exchange and refresh share one decoder.

The version 1 secret payload contains only `format_version`, `access_token`, `refresh_token`, and `account_id`. The public account ID must match the payload. The driver rejects malformed or header-unsafe values. It produces a Bearer header and `ChatGPT-Account-Id`. OAuth tokens and raw identity tokens stay out of public results.

Initial authorization requires both tokens. Refresh requires a new access token and keeps the old refresh token if the response omits its replacement. Explicit null is invalid for a replacement token. A supplied `expires_in` must be a positive integer no greater than one year. Missing or null expiry means unknown.

A token endpoint 401, an `invalid_grant` on 400, or an explicit expired, reused, or invalidated refresh token requires a new login. Other transport or decoding errors report `credential_refresh_failed` and preserve the existing grant. A 403, 429, or server failure alone does not establish token invalidity.

### Service and account scope

The service policy restricts the final endpoint to the `https://chatgpt.com/backend-api/codex/responses` subtree. A missing grant fails at request time. An unattended task cannot initiate browser login.

### Request and replay

The template maps `session.id` to the `session-id` header. Tool continuation, retries, and recovery in one session reuse that identity. Requests use server-sent events, `store=false`, local context, and the active run's instructions and tools. They do not depend on `previous_response_id`.

Native output items are reusable only with compatible provider, protocol, model, and account scope. Otherwise OURO rebuilds the input from saved messages and tool results. Changing accounts never sends the other account's opaque replay data.

### Limits and accounting

The policy sets `supports_output_limit=False`. A configured `max_output_tokens` reserves local capacity. The adapter omits it on the wire, so actual output can exceed the reserve.

The template declares image input. Available models and quota depend on the account. The ledger records reported tokens and the subscription billing mode. Missing cost stays unknown. OURO does not distribute a subscription fee across requests.

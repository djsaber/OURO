# Authorization drivers

An authorization driver implements one managed login protocol. It starts an attempt, optionally refreshes a grant, and encodes an active record into request headers and a stable account scope. The credential service decides when to save the grant. The host displays the login challenge.

## Driver contract

The descriptor supplies a stable driver ID, display name, supported methods, and a finite, nonnegative refresh lead time. The ID `static` is reserved for direct credential resolution. Reject unknown methods before starting an attempt.

A browser challenge carries an HTTPS authorization URL and an expiry. A device challenge carries a verification URI, user code, expiry, and optional complete verification URI. Only the initiating host receives these fields. Keep them out of status snapshots, events, and logs.

## Attempt lifetime

`begin_authorization` owns setup until it returns an attempt. If setup fails or is cancelled, the driver releases any listener and client it opened.

`TaskAuthorizationAttempt` starts one exchange. It converts the absolute expiry to a monotonic deadline and enforces it even without a waiter. Concurrent calls to `wait` share the result. Cancelling one waiter leaves the exchange running.

`cancel` and `close` stop unfinished work and join the same cleanup task. Cleanup has a separate time limit so an expired challenge can still release resources. A successful result becomes available only after cleanup succeeds. A completed grant remains readable after close. Login succeeds once the credential service saves it.

## OpenAI browser flow

The built-in `openai-codex` driver exposes `browser`. Trusted application setup supplies its client ID. It uses `https://auth.openai.com`, random state, S256 PKCE, and the scopes `openid profile email offline_access`. The host controls browser launch.

The listener binds to `127.0.0.1:1455`. The redirect URI is `http://localhost:1455/auth/callback`. An occupied port fails setup without disturbing the existing listener. The callback must use the expected GET path and a single matching state. Token exchange and refresh share one decoder.

The version 1 secret payload contains only `format_version`, `access_token`, `refresh_token`, and `account_id`. The public account ID must match the payload. The driver rejects malformed or header-unsafe values. It produces a Bearer header and `ChatGPT-Account-Id`. OAuth tokens and raw identity tokens stay out of public results.

Initial authorization requires both tokens. Refresh requires a new access token and keeps the old refresh token if the response omits its replacement. Explicit null is invalid for a replacement token. A supplied `expires_in` must be a positive integer no greater than one year. Missing or null expiry means unknown.

A token endpoint 401, an `invalid_grant` on 400, or an explicit expired, reused, or invalidated refresh token requires a new login. Other transport or decoding errors report `credential_refresh_failed` and preserve the existing grant. A 403, 429, or server failure alone does not establish token invalidity.

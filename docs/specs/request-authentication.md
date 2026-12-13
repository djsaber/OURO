# Authentication for model requests

Each outbound model attempt obtains a single authentication snapshot for its final URL. Headers, credential revision, and account scope come from that snapshot. The request uses the same scope when deciding whether to replay native model state.

## Resolve the destination

Managed authentication checks the final target before reading credentials. The configured target specifies an HTTPS origin and a path subtree. Host and effective port must match exactly, with 443 as the default. A path must equal the configured prefix or descend from it at a slash boundary. For example, `/api-other` is outside `/api`.

User information, fragments, control characters, backslashes, dot segments, and percent-encoded paths are rejected. Model POST requests disable automatic redirects. Both JSON and streaming requests treat a redirect response as an HTTP failure.

Static credentials use a local random binding for replay. Managed scope combines the service identity and the driver's account scope. It excludes token bytes and refresh revisions. A normal refresh therefore preserves compatible replay. A successful logout blocks new acquisitions. An already authorized request can finish unless explicitly aborted.

## Build the headers

The authenticator returns immutable headers. The driver can request a proactive refresh before expiry. The default lead time is 60 seconds. A cached adapter resolves credentials for each attempt.

Ordinary headers are resolved once per call. Retries reuse those values while reacquiring authentication. The default user agent is `ouro/<version>`. A custom header cannot conflict with an authentication header, even with different capitalization. Managed routes reserve authorization, proxy authorization, API key, cookie, and host headers. The transport controls framing, connection, content, and encoding headers.

Errors from custom headers or managed credentials omit sensitive values, raw response bodies, and authentication URLs.

## Retry and report errors

Inference and connection checks share a retry budget across all three built-in protocols. Any model output, including hidden reasoning and partial tool arguments, ends retry eligibility.

- On a first 401 before output, if an attempt remains, reread the failed revision under lock. Reuse a newer record or refresh once. A second 401 or unavailable recovery returns `authentication_required`.
- A 403 returns `access_denied` without refreshing credentials.
- A 429 uses the service policy to distinguish `quota_exhausted` from `rate_limited`. Exhausted quota prevents a short retry.
- Transient failures use bounded backoff. `Retry-After` accepts seconds or an HTTP date. If the required wait exceeds the maximum, report failure instead of retrying early.

The execution pipeline records a safe `error_code` in the run checkpoint. The `run_failed` event and `ouro run --json` expose it. No authentication material belongs in public diagnostics.

## Adapter lifetime

A managed route needs a registered driver, service policy, and credential reference. Adapter creation can precede login. A request without a valid grant fails when acquiring credentials.

The engine caches built-in adapters by effective options. A binding change selects the corresponding adapter on the next lookup. Engine shutdown and standalone checks release adapters before closing the credential service.

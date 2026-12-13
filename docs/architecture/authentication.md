# Provider authentication

A provider instance selects a model protocol, an authorization driver and a credential reference. A configured endpoint identifies the model route. The same Responses, Chat Completions or Anthropic Messages codec handles every supported authentication arrangement for its protocol. The configured service determines the target and allowed request headers.

## Ownership

| Owner | Responsibility |
|---|---|
| Provider configuration | Persist public connection settings, endpoint overrides and credential references. Resolve the service policy for each provider. |
| Login operations | Start an authorization attempt, present its challenge, track its completion and handle cancellation. A host owns its outstanding operations. |
| Authorization driver | Implement the authorization exchange, callback validation, token exchange and refresh for its service. |
| Credential service | Coordinate access, refresh and logout for a credential. Check the expected revision when committing the grant. |
| Credential store | Publish records atomically using restricted paths and coordinate access across local processes. |
| Request authenticator | Resolve credential material at the point of use and apply it to an allowed target. |
| Protocol adapter | Encode model inputs, apply the retry policy, decode streamed events and report provider usage. |

The credential and driver contracts are independent of the filesystem store and transport. Login operations receive credential services, configured drivers and a function that supplies current provider bindings. The host presents public views of a challenge or credential. [Login operations](../../ouro/auth/operations.py) · [Public views](../../ouro/auth/views.py) · [Driver contracts](../../ouro/auth/driver_contracts.py)

## Login and conditional commit

The composition root opens the credential store for a local authentication command. It closes login operations before releasing the credential service, including when the host cancels the command. Opening authentication alone leaves session and task storage untouched. [Composition root](../../ouro/bootstrap.py) · [Lifetime tests](../../tests/auth/test_local_provider_auth.py)

A login captures the selected driver, managed credential, service and request targets. Before publishing the grant, its owner holds the provider configuration lock and verifies that the same authorization still applies. A configuration edit that changes an endpoint target or the credential binding prevents publication. Editing an unrelated display field leaves the authorization valid. Cancellation and credential revision conflicts settle through the same bounded operation. [Binding resolution](../../ouro/provider_routing.py) · [Login and conflict tests](../../tests/auth/test_provider_auth.py)

Status reads report the current credential summary, effective expiry and provider bindings. A refresh owns the credential while it exchanges and saves new material. Logout invalidates the saved grant. Operators can inspect which providers share the credential before acting on it.

## Subscription requests

The OpenAI driver handles the external-browser PKCE exchange and the loopback callback. Its service registration restricts managed authentication to the configured Codex request target. The Responses adapter owns the body and continuation envelope. An authentication retry before visible output participates in the transport attempt budget. The provider reports measured usage for the request, including subscription billing attribution. [Driver](../../ouro/auth/drivers/openai_codex.py) · [Service registration](../../ouro/provider_routing.py)

Configuration files and transfer archives carry managed credential references. The credential store owns the associated secret material. Driver failures and public diagnostics expose stable error codes. [Integration tests](../../tests/cli/test_codex_subscription.py)

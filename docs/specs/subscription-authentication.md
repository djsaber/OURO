# Codex subscription requests

The `openai-codex` product combines managed browser authorization with the Responses protocol. Selecting Responses on a custom API key provider does not grant subscription access.

## Account binding

Each instance references a local managed credential. The browser driver verifies callback state and exchanges the grant. Saving requires the original provider binding to remain valid. The service policy limits requests to the configured `https://chatgpt.com/backend-api/codex/responses` subtree.

A missing grant fails at request time. An unattended task cannot initiate browser login. A refresh can preserve the same account scope. Logout clears the local grant for every provider using it.

## Request and replay

The template maps `session.id` to the `session-id` header. Tool continuation, retries, and recovery in one session reuse that identity. Requests use server-sent events, `store=false`, local context, and the active run's instructions and tools. They do not depend on `previous_response_id`.

Native output items are reusable only with compatible provider, protocol, model, and account scope. Otherwise OURO rebuilds the input from saved messages and tool results. Changing accounts never sends the other account's opaque replay data.

## Limits and accounting

The policy sets `supports_output_limit=False`. A configured `max_output_tokens` reserves local capacity. The adapter omits it on the wire, so actual output can exceed the reserve.

The template declares image input. Available models and quota depend on the account. The ledger records reported tokens and the subscription billing mode. Missing cost stays unknown. OURO does not distribute a subscription fee across requests.

# Provider account management

A provider instance selects a protocol, authentication driver, and credential reference. `ProviderAuthService` coordinates local account operations for both terminal and command-line clients. Static API keys have no managed login methods.

## Login

1. Query `methods(provider_id)` and select a supported method.
2. `begin` captures the connection binding and credential revision. It returns an operation ID and a challenge for the initiating host.
3. `operation` reads an immutable status snapshot. `wait` observes the same operation until it finishes. Neither starts another exchange.
4. After the driver releases its resources, the service verifies the binding and saves the grant. The host reports success only after that write succeeds.

Cancelling a waiter leaves login active. Explicit `cancel` stops unfinished work, waits for cleanup and any admitted write, and returns the actual outcome. Repeated cancellation is safe. Closing the service stops new logins and settles all pending operations, even if cleanup fails for one of them.

Setup has a default timeout of 30 seconds. The service retains up to 64 operations by default. When full, it evicts the oldest finished operation. If all are pending, it refuses another login.

## Binding checks

The captured binding includes the provider ID, product type, protocol, driver, credential ID, service policy, provider URL and path, and any endpoint that overrides the target. Changing a timeout or switching between models with the same target leaves the binding valid.

The service holds no configuration lock during network activity. To commit, it acquires the credential lock and checks the current binding under the configuration lock. Both locks share one deadline. A removed or replaced provider, changed binding, or conflicting credential revision prevents the write. Cancellation before write admission also prevents a late save.

## Local status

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

## Shared accounts

`credentials` lists safe summaries including unbound records. `bound_provider_ids` describes current references. A damaged record causes an explicit error. `logout` acts through a provider and `forget` acts by credential ID. Both clear the same local material for every provider using it. Neither changes configuration or revokes a remote account.

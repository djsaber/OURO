# Managed credential storage

A managed credential belongs to one OURO home. Multiple provider instances can reference it. The credential service coordinates login commits, refresh, logout, and shutdown. The file store provides restricted snapshots, atomic replacement, and a cross-process lock for each credential.

## Files and visibility

The ID is `cred_` followed by 32 lowercase hexadecimal digits. The store derives `credentials/<credential_id>.json` and a sibling `.lock` file from the ID. Callers supply an ID, never an arbitrary path.

A version 1 record includes the credential and driver IDs, revision, status, and applicable identity, expiry, and secret payload. An active record requires secret material. A logged-out record retains no secret, expiry, or account summary. Public summaries contain only safe metadata. A display name or account ID does not establish entitlement.

Records are plain text protected by filesystem permissions. POSIX directories use mode 0700 and files use 0600. Windows uses a protected access control list for the current process user. The store restricts the empty temporary file before writing secrets, flushes and synchronizes it, then replaces the target atomically. A permission failure prevents writing. A failed replacement preserves the prior file.

## Conditional writes

A login commits a complete grant only at the expected revision. A missing record has revision zero. A binding guard can verify that the requesting provider still uses the same account and service. Cancellation can prevent a write before admission. Once writing begins, the caller waits for its actual outcome.

Refresh takes the observed revision and rereads the record under the credential lock.

| Observed under the lock | Result |
|---|---|
| Missing, logged out, or marked for reauthorization | Require login |
| Driver mismatch or revision below the expected value | Report a credential conflict |
| Newer active revision | Reuse the newer record |
| Matching active revision | Refresh once and atomically store the complete grant |

A definitive authentication failure marks that revision as requiring login. Timeout, network failure, or a failed local save leaves the prior material intact. If a service rotated a token before a local save failed, login may be necessary. Error messages omit raw payloads and upstream exception text.

## Logout and shutdown

Logout and forget clear material under the same lock. The store advances the revision and retains a `logged_out` record, even for a previously missing credential. This prevents a late revision-zero commit from restoring access. Repeated logout is idempotent. Removing a provider alone leaves the credential intact.

Lock waits are bounded and cancellable. Once the service accepts a refresh, an individual waiter can leave without interrupting the exchange or save. Shutdown stops admission and waits for owned operations and file work to settle.

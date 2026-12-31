# Usage and billing

`ProviderUsage` carries the token counts, optional cost in micro-USD and billing mode reported for a request. Total tokens equal input plus output. Cache reads and writes provide a breakdown. Context estimates do not enter the ledger.

`ProviderUsage.for_session` and `ProviderUsage.for_plugin` build a `UsageEntry` from the report and the request identity. The `agent` and `compaction` purposes require a session, run and root session. The `plugin` purpose requires an owner and excludes a run ID. The billing mode is `unknown`, `usage_based` or `subscription`.

## Storage and consistency

`UsageLedger` implements `UsageLedgerPort` in the same `ouro.db` as the session ledger. SQLite transactions cover the following records.

- `usage_entries` retains the original provider reports. Repeating a request with the same facts is idempotent. Conflicting facts fail the transaction.
- `usage_bindings` associates each request with the active `ModeEdit.usage_binding` values selected when preparing the request. A binding survives mode rotation when the plugin supplies the same identifier. Missing provider usage makes the total unknown.
- `usage_audit` records each accepted report, correction and reset. `usage_adjustments` maps each affected entry to its current correction or reset. This keeps billing changes separate from the original provider report.
- `billed_usage` projects the effective values for billing queries. Corrections and resets leave the original reports available for consumption checks.

## Run consumption

`query_run_usage` and `query_session_tree_usage` summarize raw entries by run and root session respectively. `OuroEngine` reads run totals when presenting execution results. `Recovery` includes child run usage in the delegation result. A summary with no reports has `requests == 0`. A report with zero tokens counts as one request.

The turn pipeline and compaction service settle each provider report against its request ID. The session ledger checks the request, session, and run before writing the report in the same settlement transaction. A stream without a usage report leaves consumption unknown. Inspecting request metadata never fabricates a report.

`tree_consumption` includes the parent run and its delegated sessions. Token budgets require enough distinct agent reports to account for each run's rounds. Compaction tokens count toward consumption but cannot replace an absent agent report. When required data is missing, `remaining_budget` rejects a new delegation with `usage_unavailable`.

## Query and correct entries

`UsageSelection` uses an inclusive start and exclusive end. `summarize` supports ordered grouping by `date`, `provider`, `endpoint`, `model`, `workspace`, `session`, `run`, `plugin`, `purpose` and `billing_mode`. `OuroEngine.daily_usage` uses `query_period_usage` with `UsageQuery(group_by="date")`.

`list_entries` sorts by `(occurred_at, entry_id)` descending. `audit` sorts by descending event sequence. Both accept limits from 1 to 10,000. Use `next_cursor` with the same filters to read another page. A null cursor marks the end.

`UsageSummary.cost_microusd` sums known amounts and stays `None` when every cost is unknown. A reported zero counts toward `priced_requests`. The difference between `requests` and `priced_requests` counts unpriced requests. Subscription status alone supplies no price.

`UsageCorrection` requires a note and at least one change. Setting a cost and clearing it are mutually exclusive. The CLI presents the stored micro-USD values as USD estimates.

Corrections create audit events. Queries use the local ledger without fetching account quota or allocating a subscription fee to individual requests.

## Command output

Filters accept multiple providers, endpoints, models, workspaces, sessions, runs, purposes, and billing modes. Workspace paths resolve to absolute paths.

`--since` includes the start instant. A bare `YYYY-MM-DD` in `--until` includes that entire UTC day. A timestamp in `--until` excludes the end instant. Timestamps without an offset use UTC. The CLI also accepts `YYYY-MM-DDZ` as midnight at the start of that UTC day.

```bash
ouro usage summary --since 2026-09-01 --until 2026-09-30 --workspace . --provider <provider_id> --group-by date --group-by model
ouro usage summary --group-by billing_mode --json
ouro usage list --session SESSION_ID --limit 50 --json
ouro usage list --before '{"occurred_at":"2026-09-24T00:00:00Z","entry_id":"ENTRY_ID"}' --json
ouro usage audit --before 100 --limit 50 --json
```

Pass `next_cursor` from a list or audit result to `--before` with unchanged filters. The CLI distinguishes unpriced requests and partial totals. The welcome page shows requests, input and output tokens, and cache hits without displaying costs.

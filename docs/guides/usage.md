# Inspect token usage and costs

OURO records provider reports for individual model requests in the selected home. Reports cover ordinary turns, compaction, and standalone plugin requests. Local context estimates are excluded. Cached reads and writes are part of input tokens. Total tokens equal input plus output.

## Query the ledger

Use the same home for all commands. Replace IDs, dates, and model names with values from your installation.

```bash
ouro usage summary --home ./.ouro-dev
ouro usage summary --home ./.ouro-dev --since 2026-07-01 --until 2026-07-15 --group-by date --json
ouro usage summary --home ./.ouro-dev --group-by billing_mode
ouro usage summary --home ./.ouro-dev --purpose plugin --group-by plugin
ouro usage list --home ./.ouro-dev --purpose compaction --limit 100
ouro usage show <usage_entry_id> --home ./.ouro-dev --json
```

Dates use UTC. A date without a time includes the entire day in `--until`. Repeat a filter to match any listed value. Combine filters to narrow results by provider, endpoint, model, session, run, plugin, or purpose.

An estimated cost is in USD. A missing amount is unknown, even for a subscription. A partial total includes only priced requests. Billing mode reflects the original request.

## Correct a report

Inspect the entry and compare it with the provider invoice. Supply a note with each change. A reset affects every matching entry, so first inspect the same filters with `usage list`.

```bash
ouro usage modify <usage_entry_id> --home ./.ouro-dev --input-tokens 1234 --estimated-cost 0.42 --note "Invoice correction"
ouro usage reset --home ./.ouro-dev --model old-model --note "Start a new accounting period" --force
ouro usage audit --home ./.ouro-dev --limit 100 --json
```

Corrections and resets add audit records. Original reports remain available for consumption checks.

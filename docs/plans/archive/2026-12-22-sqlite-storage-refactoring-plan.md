# SQLite storage review and refactoring plan

Reviewed on 2026-12-22 against `ab10a7d` (`dev`, SQLite `user_version = 9`, session archive `version = 4`). Archived on 2026-12-23. The review covered [ouro/adapters/sqlite/](../../../ouro/adapters/sqlite/), [ouro/kernel/ports/storage.py](../../../ouro/kernel/ports/storage.py), input serialization in [ouro/app/sessions/inputs.py](../../../ouro/app/sessions/inputs.py) and [ouro/tui/runtime/decoders.py](../../../ouro/tui/runtime/decoders.py), transfer archives, recovery paths, and isolated SQLite benchmarks.

## Implementation review

The final SQLite v10 layout has **23 tables, 1 view and 19 explicit indexes**. Session archives use manifest v5 with 15 tables. See the [storage compatibility note](../../specs/session-persistence.md#storage-and-ownership) before switching homes. The proposal and baseline below record the original decision criteria.

The experimental 22-table build also wrote `user_version = 10`. Its billing layout is incompatible with this revision. Use a fresh home for this build and keep any experimental data with the build that wrote it.

- **Short inputs keep their complete metadata.** In alternating reads of 100 single-block messages, reconstructing a 16-character prompt cost about 8% more than decoding the original JSON. At 512 characters the two paths were close. The writer elides fields only from exact matches of at least 512 characters. The codec escapes a caller's own `_input_elided` field and rejects contradictory markers during import.
- **Mode changes and forks use one snapshot encoder.** Every imported snapshot, including historical ones, must satisfy the same mode invariants. Imported calls and outcomes also pass the kernel's tool fact checks, including the separate timing rules for program parents.
- **The schema omits both candidate indexes from gates 5A and 5B.** A binding is written with the request's session ID in the same transaction. Import checks each binding against the pair of session ID and request ID.
- **The inline pointer failed gate 5C** because it did not consistently meet the 150 ms write-lock limit. The separate two-column `usage_adjustments` table uses `entry_id` as its key with `WITHOUT ROWID`. This avoids a second index on the key and keeps billing changes out of the original reports.

### Local measurements

These checks used disposable homes on Windows 11, Python 3.14.6 and SQLite 3.53.1. Both revisions used the same input shapes. The results describe these workloads only.

| Workload | Baseline `ab10a7d` | Reviewed v10 |
|---|---:|---:|
| Active pages for 160 queued and consumed TUI prompts of 8 KiB each | 1,750 | 1,105 |
| Active pages after recycling a tree of 4,096 messages of 128 bytes each | 740 | 595 |
| TUI history page P50, text / media (ms) | 10.39 / 11.53 | 9.64 / 11.31 |
| Request write P95, text / media (ms) | 1.40 / 1.41 | 1.20 / 1.67 |
| Request write P99, text / media (ms) | 3.31 / 3.93 | 18.88 / 25.60 |

The session timings pool two runs of [session_io](../../../dev/benchmarks/session_io.py) per revision with 4,096 messages and 100 samples per run. The second pair reversed the run order. Page reads improved at the median, but request writes showed higher tail latency. A separate probe timed both the request and settlement commits. Both revisions showed periodic stalls in one or the other commit. Disabling WAL auto-checkpointing **only in disposable test homes** brought both commit P99s below 3 ms on both revisions. The evidence points to checkpoint timing, and does not establish a universal tail-latency improvement. Runtime WAL and durability settings are unchanged.

For the concurrent test, one process reset every other report by model while another settled a new request. The second process started at the reset's first read inside the write transaction. The measured interval ran from `BEGIN IMMEDIATE` to the first insert. With 50,000 reports, the inline candidate ranged from 130 to 270 ms across repeated runs. The final separate table measured 143, 167 and 157 ms, with no busy timeouts. The same test with 10,000 reports measured 21–35 ms. Wide resets can still delay settlement beyond 150 ms.

## Scope and baseline

| Measure | Baseline at review |
|---|---|
| SQLite adapter source (`ouro/adapters/sqlite/*.py`) | 15 files and 4,010 lines |
| Schema definition (`ouro/adapters/sqlite/schema.sql`) | 202 lines |
| Schema objects | 25 tables, 1 view (`billed_usage`), 18 explicit indexes |
| Session archive table inventory (`_TABLES`) | 17 tables (`manifest.json` version 4) |
| Storage test suite (`tests/storage/*.py`) | 17 files and 2,199 lines |
| Database format identifiers | `application_id = 1330991695`, `user_version = 9` |

A single SQLite database (`ouro.db`) serves four distinct domains—session execution, subagent delegation, scheduled tasks, and the global usage ledger—plus recycle-bin recovery. File-backed binary resources (`resources/`), restricted credentials (`credentials/`), and human-readable JSON settings (`config/`) remain outside `ouro.db`.

The review found that most of the 25 tables reflect genuine cardinality, lifecycle, foreign-key, or hot-cold storage boundaries. Four concrete defects warrant refactoring:

- **Repeated user input text**: A regular TUI single-text-block submission stores up to five copies of the same text across `queued_inputs.payload_json` (2), `messages.content_json` (1), and `messages.meta_json` (2). Long-prompt paging reads and database size grow linearly with the duplication.
- **Duplicate mode authority**: Active session modes are stored in full in both `session_modes` (9 columns) and the head snapshot of `mode_versions`. Every new session also inserts a placeholder `(session_id, 0, '[]')` row, and mode mutations, undo, branch, and import all synchronize and reconcile both tables.
- **Redundant tool-start table**: `tool_starts` duplicates the five-column primary key `(session_id, run_id, batch_id, tool_call_id, attempt)` of `tool_calls` solely to store one timestamp (`started_at`). Every tool lookup joins both tables even though `ToolCallRecord.started_at` is already an attribute on the call record.
- **Row-per-record trash amplification**: `trash_records` is write-only in production code. Recycling a session tree writes thousands of individual rows across 17 tables into live `ouro.db`, inflating write work and index overhead.

## Decisions and tradeoffs

The following decisions are locked for this plan:

- **Format compatibility (clean cutover, no v4 translation layer)**: The project is in `0.x` development and already rejects mismatched database and archive versions (`database.py`, `ouro/transfer/archive.py`). All schema-breaking changes will ship in one coordinated bump to SQLite `user_version = 10` and session archive `version = 5`, without maintaining a bidirectional v4 translation layer in `archive.py`. Release notes in [CHANGELOG.md](../../../CHANGELOG.md) will document the incompatibility per [RELEASING.md](../../../RELEASING.md).
- **Mode state authority (single table, nullable version)**: `session_modes` will be removed in favor of `mode_versions` as the sole source of truth, with nullable `sessions.mode_version` and `messages.before_mode_version` plus a partial index `sessions_active_mode`. Compared with retaining a 4-column projection table, this removes one table and all cross-table synchronization, eliminates per-session `version = 0` placeholder rows, makes `mode_version` consistent with the existing nullable composite foreign keys on `sessions` (`active_run_id`, `last_message_id`, `active_compaction_id`), speeds up mode updates (~28% in isolated tests), and avoids any lookup on mode-less sessions. The only tradeoff is ~1 ms additional latency on the low-frequency plugin-disable query (`mode_owners` over 3,000 sessions) and moving `exclusive_domain` uniqueness checks from table DDL to shared domain and snapshot validation.
- **Target table shape**: Consolidating `tool_starts` and removing `session_modes` brings `ouro.db` from **25 tables to 23 tables** (and `_TABLES` from 17 to 15), plus 1 view. Three secondary optimizations (`message_resources` reverse index, `usage_bindings` same-session constraint, and inlining `usage_adjustments`) are gated on isolated verification in Stage 5; adopting the `usage_adjustments` inline pointer would further reduce the schema to **22 tables**.

The following table boundaries remain intentionally separate:

| Table group | Reason to preserve |
|---|---|
| `tool_outcomes` | Hot-cold physical isolation from mutable `tool_calls`, write-once observation semantics, late observations on aborted/unknown calls, and FK parent for `outcome_resources`. |
| `prepared_resources` and `session_resources` | SQLite lacks filtered foreign keys; draft uploads precede session creation, while `session_resources` enforces `REFERENCES sessions` and anchors `message_resources` and `outcome_resources`. |
| `message_resources` and `outcome_resources` | Distinct parent keys (message vs. five-column tool outcome) and distinct cascade/retention rules; a polymorphic link table would break SQLite foreign keys and `ON DELETE CASCADE`. |
| `queued_inputs` and `messages` | Independent admission lifecycle (`pending`, `held`, `consumed`, `cancelled`), coalescing uniqueness, and receipt identity; cancelled or unconsumed inputs never enter transcript history. |
| `delegations` and `sessions` | Delegations exist before (and may fail or cancel without) a child session, and own root-scoped idempotency, frozen authority, budgets, and independent optimistic-locking revisions. |
| `tasks` and `task_executions` | Mutable schedules vs. immutable claimed occurrences (`UNIQUE(task_id, scheduled_at)`), independent of session archive and trash boundaries. |
| `usage_entries`, `usage_audit`, and `usage_bindings` | Home-global billing lifecycle independent of session deletion; `usage_audit` supports multi-entry `reset` and monotonic cursor paging; `usage_bindings` distinguishes missing reports from zero usage without scanning `request_snapshots.context_json`. |
| `session_lineage` | Strict `1:0..1` extension of `sessions` with modest lookup benefit; kept separate to avoid widening the 23-column `sessions` table. |

## Behavior to preserve

- **Storage ports and domain contracts**: All protocols in [ouro/kernel/ports/storage.py](../../../ouro/kernel/ports/storage.py) and caller-visible models (`MessageRecord.meta`, `ToolCallRecord`, `SessionSnapshot`, `BilledUsage`) remain unchanged.
- **Two-phase tool durability**: [ToolBatchExecutor](../../../ouro/app/execution/tools.py) must still commit `started_at` with `durable=True` before invoking any external handler and commit `tool_outcomes` in a separate `durable=True` transaction after return. `started_at` remains write-once; `program_parent` timing semantics and late-observation isolation remain intact.
- **Trash recovery and raw-byte fidelity**: `trash_trees` must continue acting as the commit sentinel for both `trash_*` deletions and `replace_*` archive imports during `trash.recover()`. Undecodable UTF-8 (`text_hex`) and raw BLOBs (`blob_hex`) must round-trip losslessly.
- **Strict format protection**: Opening a non-empty database with an unrecognized `user_version` or `application_id` must raise `ValueError` without modifying file bytes.

## Proposed storage design

### Input payload deduplication

Add symmetric helpers `encode_message_meta(content, meta)` and `decode_message_meta(content, meta_json)` in [ouro/adapters/sqlite/records.py](../../../ouro/adapters/sqlite/records.py). This change requires no DDL modification and preserves `queued_inputs.payload_json` verbatim.

- Elide redundant body fields from stored `meta["input"]` only when they can be reconstructed losslessly from the same row's `text_content` or `content_json`:
  - Plain text: `isinstance(content, str)`, `meta["input"]` is a `dict`, `input.get("text") == content`, and `"content"` is absent.
  - TUI single text block: `content == [{"type": "text", "text": s}]` (exact keys `{"type", "text"}`), `meta["input"]` is a `dict`, `input.get("content") == content`, and any present `input["text"]` equals `s`.
- Record an explicit internal marker (for example `_input_elided`) listing the elided keys while keeping `attachments`, `resource_ids`, `skills`, `source_history`, and all other fields untouched. On decode, restore the elided keys from the row content and strip the marker.
- Leave non-matching rows unchanged, including multi-block messages, skill activations, hook-rewritten bodies, and the leading attachment-receipt `harness` message produced by [attachments.py](../../../ouro/app/sessions/attachments.py).
- Wire `encode_message_meta` into both [history.append_step](../../../ouro/adapters/sqlite/history.py) and [fork.copy_history](../../../ouro/adapters/sqlite/fork.py) so branched messages do not re-inflate `meta_json`.

### Session mode single source of truth

Remove `session_modes` and make `mode_versions` the sole authoritative store of non-empty mode snapshots:

- Change `sessions.mode_version` and `messages.before_mode_version` to nullable `INTEGER` (default `NULL` meaning no active modes). Existing composite foreign keys `FOREIGN KEY(session_id, mode_version) REFERENCES mode_versions(session_id, version)` and `FOREIGN KEY(session_id, before_mode_version) REFERENCES mode_versions(session_id, version)` natively accept `NULL` under SQLite's `MATCH SIMPLE` semantics.
- Constrain `mode_versions.version` to `CHECK(version > 0)` and forbid empty `'[]'` snapshots. Remove the `(session_id, 0, '[]')` insert from [ledger.create_session](../../../ouro/adapters/sqlite/ledger.py).
- Add a partial index covering only sessions with active modes:

```sql
CREATE INDEX sessions_active_mode
ON sessions(session_id, mode_version)
WHERE mode_version IS NOT NULL;
```

- In [history.change_modes](../../../ouro/adapters/sqlite/history.py), allocate `COALESCE(MAX(version), 0) + 1` when `after.modes` is non-empty; when releasing the last active mode, set `sessions.mode_version = NULL` without inserting an empty snapshot (preserving older `mode_versions` rows referenced by historical messages for undo).
- In [records.py](../../../ouro/adapters/sqlite/records.py), unify mode decoding under `decode_mode_snapshot(raw)` validating non-empty lists, `ActiveMode` fields, `branch_policy in {"copy", "reset", "reject"}`, unique `mode_id`, and unique non-null `exclusive_domain` (also enforced in `ActiveMode.__post_init__` in [ouro/kernel/session.py](../../../ouro/kernel/session.py)). Join `sessions LEFT JOIN mode_versions` in `records.snapshot` so mode-less sessions perform zero JSON parsing.
- In [fork.copy_history](../../../ouro/adapters/sqlite/fork.py), exclude `None` from the queried source versions and build a `version_map: dict[int | None, int | None]` so any source version whose branched modes become empty under `branch_policy = 'reset'` maps to `None` rather than writing `'[]'`.
- In [catalog.py](../../../ouro/adapters/sqlite/catalog.py), drive `mode_owners` filtering from `sessions_active_mode` (`WHERE mode_version IS NOT NULL`) joined to `mode_versions` and `json_each(mv.modes_json)`.
- In [archive.py](../../../ouro/adapters/sqlite/archive.py), drop `"session_modes"` from `_TABLES`, validate every `mode_versions` row via `decode_mode_snapshot`, and remove the legacy cross-table reconciliation block.

### Tool start consolidation

Drop `tool_starts` and fold `started_at` into `tool_calls`:

- Add `started_at TEXT` and `CHECK(status NOT IN ('running', 'unknown_outcome') OR started_at IS NOT NULL)` to `tool_calls`.
- In [tools.py](../../../ouro/adapters/sqlite/tools.py), remove all `LEFT JOIN tool_starts` clauses from `load_call` and `load_calls`, write `started_at` directly on `INSERT`, and preserve write-once behavior on `UPDATE` with `started_at = COALESCE(started_at, ?)` alongside [validate_call_transition](../../../ouro/kernel/tool.py).
- Drop `"tool_starts"` from `_TABLES` in [archive.py](../../../ouro/adapters/sqlite/archive.py).

### Chunked trash storage

Keep `trash_trees` unchanged as the recovery commit marker and replace row-per-record writes in `trash_records` with table-scoped JSON array chunks:

- Rename `trash_records.record_json` to `records_json TEXT NOT NULL` storing an ordered JSON array of row objects per `(trash_id, table_name, position)`.
- In [trash.publish](../../../ouro/adapters/sqlite/trash.py), stream each table in `reversed(_TABLES)` ordered by `rowid` under the existing `_text` factory and `blob_hex` encoder, flushing a chunk near 128 KiB UTF-8 size. Emit any single row exceeding 128 KiB as its own one-element array chunk to keep memory bounded.
- Add a lightweight `iter_trashed_rows(db, trash_id, table_name=None)` helper in `trash.py` for tests and forensic inspection.

### Conditional evaluation gates

Evaluate three optional items before freezing `user_version = 10` so any accepted DDL change ships in the same format bump:

- **Gate 5A (`message_resources` reverse index)**: Test `CREATE INDEX message_resource_owners ON message_resources(session_id, resource_id)` against write, fork, and import workloads alongside the known ~260x lookup speedup in `Resources.remove`. Adopt if write/fork/import P95 overhead stays below 5%.
- **Gate 5B (`usage_bindings` same-session ownership)**: Compare adding `UNIQUE(session_id, request_id)` on `request_snapshots` plus a composite FK on `usage_bindings` (with reversed insert order in `ledger.py`) against explicit write/import validation without an extra index on `request_snapshots`. Adopt the composite FK only if `session_io.py` `write_request` P95 overhead stays below 3%; otherwise enforce pairing explicitly during import and writes.
- **Gate 5C (`usage_adjustments` inline pointer)**: Evaluate moving `usage_adjustments.sequence` to nullable `usage_entries.adjustment_sequence REFERENCES usage_audit(sequence)` with direct conditional `UPDATE` in `reset()` and explicit-column idempotency checks in `insert_usage()`. Measure 10,000-row and 50,000-row ledgers under concurrent `record_usage()` settlement and filtered `reset()`. Adopt only if concurrent write-lock wait remains bounded (< 150 ms at 50,000 rows, zero `SQLITE_BUSY` timeouts), multi-process tests pass, and mutating a pointer column on `usage_entries` is accepted; otherwise keep `usage_adjustments` intact.

## Rollout

1. **Stage 0 (baseline and schema organization, no format change)**: Add concise domain-section comments to [ouro/adapters/sqlite/schema.sql](../../../ouro/adapters/sqlite/schema.sql) without altering definitions or order. Capture paired `ab10a7d` baselines outside the checkout using the existing suites in [dev/benchmarks/](../../../dev/benchmarks/) plus focused micro-benchmarks for TUI single-text-block paging, mode updates and `mode_owners` lookup, tool batches, daily usage and reset, 4,096-message tree recycling, and `message_resources` lookup.
2. **Stage 1 (input payload deduplication, no format change)**: Implement `encode_message_meta` and `decode_message_meta` in `records.py` and wire them into `history.py` and `fork.py`. Add round-trip, attachment dual-message, hook-rewrite, side-conversation, title, fork, and archive tests in `tests/storage/test_message_queries.py`, `tests/storage/test_fork.py`, and `tests/storage/test_archive.py`. Verify at least 40% P50 read speedup and 30% database size reduction on 8 KiB TUI single-text-block payloads with no short-text regression.
3. **Stage 2 (mode single source of truth)**: Remove `session_modes`, make `mode_version` and `before_mode_version` nullable, remove `version = 0` placeholder writes, add `sessions_active_mode`, update `records.py`, `ledger.py`, `history.py`, `fork.py`, `catalog.py`, `archive.py`, and `ouro/kernel/session.py`. Verify `EXPLAIN QUERY PLAN` uses `sessions_active_mode`, verify undo/fork/plugin-disable/malformed-snapshot tests across `tests/storage/` and `tests/app/`, and confirm at least 20% faster mode updates with no regression on session detail reads.
4. **Stage 3 (merge `tool_starts` into `tool_calls`)**: Drop `tool_starts`, add `tool_calls.started_at` and its `CHECK` constraint, remove `LEFT JOIN tool_starts` in `tools.py`, and drop `"tool_starts"` from `archive.py`. Update direct table assertions in [tests/app/test_tool_process_boundaries.py](../../../tests/app/test_tool_process_boundaries.py) and [tests/mcp/test_manager.py](../../../tests/mcp/test_manager.py). Re-run real subprocess crash-boundary tests, late-observation tests, and paired tool-batch latency benchmarks.
5. **Stage 4 (chunked `trash_records`)**: Switch `trash_records` to 128 KiB per-table `records_json` chunks in `schema.sql` and `trash.py` and add `iter_trashed_rows`. Update direct trash assertions in [tests/storage/test_trash.py](../../../tests/storage/test_trash.py), [tests/cli/test_session_commands.py](../../../tests/cli/test_session_commands.py), and [tests/server/test_engine_server.py](../../../tests/server/test_engine_server.py). Verify oversized single rows (> 128 KiB), invalid UTF-8/BLOB fidelity, rollback, interrupted recovery, and at least 10% faster deletion with 15% smaller active pages on 4,096-message trees.
6. **Stage 5 (conditional gates 5A, 5B, 5C)**: Run the three isolated benchmark and concurrency experiments and merge only the items that pass their explicit thresholds into the pending v10 schema.
7. **Stage 6 (format cutover, documentation, and full verification)**: Bump `_SCHEMA_VERSION` to `10` in [database.py](../../../ouro/adapters/sqlite/database.py) and session archive version to `5` in [ouro/adapters/sqlite/archive.py](../../../ouro/adapters/sqlite/archive.py) and [ouro/transfer/archive.py](../../../ouro/transfer/archive.py). Update version-rejection tests in [tests/storage/test_data_versions.py](../../../tests/storage/test_data_versions.py) and [tests/transfer/test_data_transfer.py](../../../tests/transfer/test_data_transfer.py). Synchronize [docs/specs/session-persistence.md](../../specs/session-persistence.md), [docs/specs/data-transfer.md](../../specs/data-transfer.md), [docs/specs/usage-and-billing.md](../../specs/usage-and-billing.md) (if 5C is adopted), and [CHANGELOG.md](../../../CHANGELOG.md).

## Evaluation and risks

### Verification gates

Run all project checks from the repository root (following [CONTRIBUTING.md](../../../CONTRIBUTING.md) and the Windows `pytest` cache convention in `AGENTS.md`) and compare paired benchmarks against the Stage 0 baseline:

```powershell
# Full test suite and branch coverage (>= 80%)
uv run --frozen --extra themes --extra ptc pytest -n 4 --dist worksteal --durations=20 --cov=ouro --cov-report=term-missing

# Static analysis, formatting, Windows type check, and bytecode compilation
uv run --frozen --extra themes ruff check ouro packages tests dev/check_distribution.py
uv run --frozen --extra themes ruff format --check ouro packages tests dev/check_distribution.py
uv run --frozen --extra themes mypy --no-incremental --platform win32 ouro packages/tui-themes/src/ouro_tui_themes
uv run --frozen --extra themes python -m compileall -q ouro packages/tui-themes/src

# Paired storage and engine performance regression checks (store reports outside checkout)
uv run --frozen --extra themes python -m dev.benchmarks.core_paths --samples 100 --compare dev/benchmarks/baselines/v0.4.12-windows.json --output ..\engine-v10.json
uv run --frozen --extra themes python -m dev.benchmarks.normalized_storage --samples 100 --output ..\storage-v10.json
uv run --frozen --extra themes python -m dev.benchmarks.session_io --messages 4096 --samples 100 --output ..\session-io-v10.json
uv run --frozen --extra themes python -m dev.benchmarks.session_io --media --messages 4096 --samples 100 --output ..\session-media-v10.json
uv run --frozen --extra themes python -m dev.benchmarks.message_truncation
uv run --frozen --extra themes python -m dev.benchmarks.session_resources --repeat 7

# Wheel build check
uv build --all-packages
```

### Key risks and mitigations

| Risk | Stage | Mitigation |
|---|---|---|
| Branched messages re-inflate `meta_json` when `fork.py` encodes restored `MessageRecord.meta` directly | Stage 1 | Route both `history.append_step` and `fork.copy_history` through `records.encode_message_meta` and assert stored JSON size in `test_fork.py`. |
| Deduplication strips fields from hook-rewritten bodies or attachment receipts | Stage 1 | Match exact content equality and keys before eliding; keep an explicit marker and leave non-matching payloads untouched. |
| Empty `'[]'` snapshots leak into `mode_versions` after mode release or `reset` branching, degrading `sessions_active_mode` | Stage 2 | Enforce `version > 0` and non-empty snapshot validation in `decode_mode_snapshot`; clear `mode_version` to `NULL` on last release and map emptied branch versions to `None` via `version_map`. |
| Duplicate `mode_id`, duplicate `exclusive_domain`, or invalid `branch_policy` enters through imported archives | Stage 2 | Enforce all three checks in `ActiveMode.__post_init__` and `decode_mode_snapshot` for both historical and active snapshots, backed by malformed-archive tests. |
| Combining start and outcome persistence breaks crash-boundary side-effect detection | Stage 3 | Preserve separate `durable=True` commits before and after tool invocation and verify all five crash points in `test_tool_process_boundaries.py`. |
| Chunked trash corrupts invalid UTF-8, BLOBs, or single rows over 128 KiB | Stage 4 | Retain `_text` and `blob_hex` encoding and emit oversized single rows as standalone one-element JSON arrays. |
| Unrecognized v9 database is partially mutated on open | Stage 6 | Preserve strict `user_version` rejection in `database.py` and extend `test_data_versions.py` to assert v9 bytes remain untouched. |
| Inlining `usage_adjustments` blocks concurrent request settlements during large resets | Stage 5C | Gate adoption on 50,000-row concurrent settlement benchmarks; keep `usage_adjustments` if write-lock wait exceeds target. |

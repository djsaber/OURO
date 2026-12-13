# Test an OURO change

Choose the smallest test that can reproduce the failure. Assert a result visible to a caller, such as persisted data after a restart or the selected item after filtering a narrow menu.

## Set up

Run from the repository root with Python 3.14 or later and uv. Install optional themes for tests that use their renderers.

```bash
uv sync --frozen --all-groups --extra themes
uv run --frozen --extra themes pytest -q tests/architecture tests/kernel
```

## Select a test boundary

- Use `tests/kernel/` for state transitions, permissions, and budgets.
- Use `tests/app/` for cancellation, retries, scheduling, and recovery. Check input identity and the number of external effects.
- Use `tests/storage/` for SQLite transactions, file ownership, rollback, and reopening a store.
- Use `tests/server/` for transport and reconnection. Exercise shared windows with `tests/tui/test_shared_engine_window.py`.
- Use `tests/cli/` for argument parsing, JSON output, error messages, and exit status.
- Use `tests/tui/` for input, navigation, rendering, and full application integration.

## Control timing and dependencies

Allocate a separate home for each case. Use temporary directories and real adapters when testing file permissions, locks, or database transactions. Substitute a controlled service for provider calls. Keep account-based probes separate from offline tests.

Signal when an operation starts, then request cancellation and check resource release. Wait for observable state with a bounded timeout. On retries and reconnections, compare the final content and identity. Network buffering can change the number of fragments.

## Check performance and presentation

Run the relevant scripts in `dev/benchmarks/` on matching platforms. Record the revision, dependency versions, cache state, data size, and sample count. Verify output as well as latency.

On a real terminal, check wrapping, input methods, paste, resize, focus, scroll position, theme contrast, animation pause, and restoration on exit. For cross-window behavior, open the same session in two terminals and resolve a pending interaction in one. The other should remove the resolved prompt.

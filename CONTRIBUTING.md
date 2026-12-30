# Contributing to OURO

Work from the repository root with Python 3.14 or later and uv. Use a disposable OURO home. Keep credentials, local settings and generated files out of commits.

## Set up the environment

Install the locked development tools, theme renderers and programmatic tool calling (PTC) runtime. Run the kernel tests to check the environment.

```bash
uv sync --frozen --all-groups --extra themes --extra ptc
uv run --frozen --extra themes --extra ptc pytest -q tests/kernel
```

## Choose a regression test

Start with the behavior a caller needs. Run the existing tests that cover it. If a case is missing, extend the smallest relevant test or add one that fails for the expected reason. Make it pass, then refactor with the same tests. Internal changes that preserve covered behavior need no new test.

Assert a result visible to a caller, such as persisted data after a restart or the selected item after filtering a narrow menu.

- Use `tests/kernel/` for state transitions, permissions, and budgets.
- Use `tests/app/` for cancellation, retries, scheduling, and recovery. Check input identity and the number of external effects.
- Use `tests/storage/` for SQLite transactions, file ownership, rollback, and reopening a store.
- Use `tests/server/` for transport and reconnection. Exercise shared windows with `tests/tui/test_shared_engine_window.py`.
- Use `tests/cli/` for argument parsing, JSON output, error messages, and exit status.
- Use `tests/tui/` for input, navigation, rendering, and full application integration.

### Control timing and dependencies

Allocate a separate home for each case. Use temporary directories and real adapters when testing file permissions, locks, or database transactions. Substitute a controlled service for provider calls. Keep account-based probes separate from offline tests.

Signal when an operation starts, then request cancellation and check resource release. Wait for observable state with a bounded timeout. On retries and reconnections, compare the final content and identity. Network buffering can change the number of fragments.

Keep source metrics and performance measurements in `dev/`. When a test also checks caching, module imports or render counts, keep the assertion that demonstrates the product failure. Check colors, spacing and animation frames manually.

## Run the checks

The full suite exercises the theme renderers and the PTC runtime. The coverage check includes branches and requires at least 80% coverage. CI runs static checks on Windows and tests runtime behavior and installation across Windows, Linux, and macOS.

```bash
uv run --frozen --extra themes --extra ptc pytest -n 4 --dist worksteal --durations=20 --cov=ouro --cov-report=term-missing
uv run --frozen --extra themes ruff check ouro packages tests dev/check_distribution.py
uv run --frozen --extra themes ruff format --check ouro packages tests dev/check_distribution.py
uv run --frozen --extra themes mypy --no-incremental --platform win32 ouro packages/tui-themes/src/ouro_tui_themes
uv run --frozen --extra themes python -m compileall -q ouro packages/tui-themes/src
uv build --all-packages
```

The explicit `win32` target checks native Windows adapters. Run platform-specific tests on their target systems and report any platforms you could not verify.

## Measure performance and check presentation

Use controlled workloads to separate storage, model streaming, layout, and terminal drawing. Compare revisions on the same platform with matching dependencies, data, viewport, and cache conditions. Alternate runs and report sample counts, median, P95, P99, and outliers. For a short sample, label the maximum explicitly.

Run the relevant scripts in `dev/benchmarks/`. Record both revisions and check the output for correctness before comparing latency.

### Engine and storage

Measure paged catalog and history queries separately from loading message bodies. Verify that input admission, consumption, and execution still refer to the same input. Streamed text and reasoning accumulate in memory. Durable writes occur at request, message, tool, and run boundaries. Check that unrelated sessions progress during external waits.

### Terminal workloads

- Startup measures initial feedback, import, mount, and input readiness separately. Record bytecode cache state.
- History uses the same snapshot, theme, date, and width. Compare cold load, reused history, first expansion, and repeated expansion. Verify serialized strip content.
- Typing measures input events, paint latency, loop delay, and garbage collection with and without welcome animation. Check for dropped keys and focus changes.
- Navigation exercises rapid theme and session changes. Verify that delayed results and saved drafts belong to the selected target.
- File selection separates directory reads, filtering, and visible row drawing. Record directory size and key sequence. Skill discovery covers cold scans, reuse, and source changes.

### Interpret the measurements

With a 1 ms loop probe, controlled reference targets are P99 delay at or below 16 ms and maximum delay at or below 32 ms. The reference P95 for key-to-editor update is 50 ms. Timer resolution, frame cadence, first imports, and competing processes can affect the tails. Measure real drawing, copying, and scrolling in the target terminal.

On a real terminal, check wrapping, input methods, paste, resize, focus, scroll position, theme contrast, animation pause, and restoration on exit. For cross-window behavior, open the same session in two terminals and resolve a pending interaction in one. The other should remove the resolved prompt.

## Check installed packages

First exercise the base installation without optional themes or PTC.

```bash
uv run --isolated --frozen pytest -q tests/kernel tests/tui/test_optional_welcome_styles.py tests/tui/test_welcome_package_recovery.py
```

After building both wheels in `dist/`, replace `<wheel>` with the path to the core wheel. Run both checks in isolated environments to verify the installed modules, CLI entry points, terminal startup, theme choices, and saved preferences.

```bash
uv run --isolated --no-project --with "<wheel>" python -I dev/check_distribution.py
uv run --isolated --no-project --find-links dist --with "<wheel>[themes]" python -I dev/check_distribution.py --themes
```

## License

Contributions use the project's [MIT License](LICENSE). Preserve applicable copyright and license notices.

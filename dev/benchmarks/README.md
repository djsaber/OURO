# Local performance measurements

Run one measurement at a time from the repository root in the locked project environment. Use a fresh output path for each run. Keep the source revision, operating system, Python and SQLite versions, workload size and sample count with the results.

## PTC runtime qualification

The [Monty probe](ptc_monty.py) runs a file search with simulated tool results in a pinned Python 3.14 environment. It requires no OURO home, credentials or model calls. Use a new report path outside the checkout. Add `--offline` once the wheels are cached.

```sh
uv run --no-project --no-build --python 3.14 dev/benchmarks/ptc_monty.py --samples 8 --output ../ptc-monty.json
```

The probe checks the managed lifecycle at startup, during initial and resumed computation, and at suspension. It repeats 256 groups of five concurrent sessions using the production adapter. Every cancelled worker must be gone when cancellation returns, within one second. The surviving session and an unrelated child must retain their results. Windows measurements include thread and handle counts after 11 and 32 seconds of idle time.

The probe shares source handling, replay policy, worker discovery and cancellation with the [production adapter](../../ouro/adapters/monty.py). The native cancellation control runs separately. Its timing and `native_cleanup_ok` stay in the report for comparison. The [workflow](../../.github/workflows/ptc-phase0.yml) verifies all four targets and compares their cold replay traces and outputs. Running the probe leaves PTC disabled.

## Engine and storage

```powershell
uv run --frozen --extra themes python -m tests.benchmarks.test_core_paths --samples 100 --compare tests/benchmarks/baselines/v0.4.12-windows.json --output engine-run.json
uv run --frozen --extra themes python -m tests.benchmarks.test_normalized_storage --samples 100 --output storage-run.json
uv run --frozen --extra themes python -m dev.benchmarks.session_io --messages 4096 --samples 100 --output session-io.json
uv run --frozen --extra themes python -m dev.benchmarks.session_io --media --messages 4096 --samples 100 --output session-media.json
uv run --frozen --extra themes python -m dev.benchmarks.active_context --repeat 3
uv run --frozen --extra themes python -m dev.benchmarks.message_truncation
uv run --frozen --extra themes python -m dev.benchmarks.session_resources --repeat 7
```

The engine benchmark uses synthetic sessions and a local provider. It measures startup through the first idle session, ten tool rounds, ten pages of 100 messages and a plugin snapshot rebuild. The report retains every measured sample after warmup. The command fails if any P95 or P99 exceeds the selected baseline.

The [release reference](../../tests/benchmarks/baselines/v0.4.12-windows.json) and [second Windows sample](../../tests/benchmarks/baselines/stage4-windows.json) cover the same four workloads. Use comparable hardware and the same operating system for latency comparisons. Pass either file to `--compare` and keep new output outside the baseline directory.

The SQLite benchmark measures cold creation, a 1,000-message write and paged reads. The focused probes exercise provider projection through three codecs, a two-message history cut at different prefix sizes, and two bounded reads of a session file. The resource probe times opening and reading the file after populating the store.

The [session I/O benchmark](session_io.py) starts with 4,096 alternating 128-byte text messages. Each iteration prepares a request, commits its header and checkpoint, reads the status and settles with one more response. It verifies a full input preview once. Over loopback HTTP and SSE the TUI reads an older page of 200 messages from 100 runs, then submits a follow-up and waits for its queue snapshot. The last workload prepares requests after a summary replaces all but 20 messages. Model network time and terminal painting are outside the measurements.

With `--media`, the same messages use structured text blocks. The last user message also references one synthetic image in a session with 100 unrelated resources. The probe times attachment enqueue through durable acceptance, cancels the item outside the timed interval and checks the image bytes in the request preview. Repeated preparation measures reuse before the image. An image earlier in the history leaves more messages to reprocess.

For a paired run, copy the same script to `dev/benchmarks/` in the baseline checkout and run the command in each source root with the same interpreter. Alternate revisions and use separate output files. Each fresh database includes one warmup per operation. Reports retain the first preparation and preview separately, raw timed samples, UTF-8 request context bytes and the closed database size. The storage figures include the warmup request.

### Session I/O comparison

The following pair compares `cdfe618c` with the session I/O changes on Windows 11 build 26300, Python 3.14.6 and SQLite 3.53.1. Each row covers 100 timed observations per version in milliseconds. The speedup uses unrounded medians.

| Operation | Baseline P50 | New P50 | P50 speedup | P95 before → after | P99 before → after | Max before → after |
|---|---:|---:|---:|---:|---:|---:|
| prepare_active | 73.558 | 3.501 | 21.01× | 109.675 → 4.018 | 114.132 → 4.410 | 116.528 → 7.479 |
| write_request | 7.015 | 0.438 | 16.01× | 20.884 → 0.525 | 30.719 → 2.569 | 31.999 → 14.138 |
| read_status | 6.388 | 0.111 | 57.71× | 8.144 → 0.129 | 9.490 → 0.205 | 9.992 → 0.398 |
| tui_page | 60.352 | 4.911 | 12.29× | 67.716 → 5.458 | 71.376 → 5.777 | 96.658 → 6.837 |
| tui_submit_to_snapshot | 18.588 | 1.620 | 11.47× | 19.952 → 2.100 | 21.506 → 2.345 | 41.993 → 21.514 |
| prepare_after_summary | 32.730 | 2.885 | 11.34× | 35.074 → 3.497 | 64.803 → 3.882 | 69.278 → 4.447 |

In this workload, 101 request contexts occupied 54,737,253 bytes before and 2,178,368 bytes after the change. The closed databases occupied 58,445,824 and 5,255,168 bytes respectively. These numbers describe new writes to synthetic sessions without attachments. Existing rows keep their original size.

First preparation took 75.491 and 36.749 ms. A full preview of the final request took 18,317.797 and 34.251 ms. Both are single observations. The repeated results apply to a growing history within one attempt. Use the separate engine and SQLite workloads above for short runs, startup and bulk writes.

## Terminal startup and history

```powershell
uv run --frozen --extra themes python -m dev.benchmarks.startup --repeat 5
uv run --frozen --extra themes python -m dev.benchmarks.tui_history --snapshot observation.json --repeat 3
```

The startup probe uses a fresh interpreter, temporary home and loopback engine. It times imports, connection, construction, bootstrap, keyboard readiness and the first headless refresh. It runs import and connection serially to isolate their costs. The [interactive entry point](../../ouro/tui/entry.py) overlaps engine launch with Textual imports, so measure the entry point separately for user-visible latency. Both paths require the composer to be enabled and focused.

For paired measurements, use the same probe with `--root` pointing to each checkout. The probe gives the engine 1.5 seconds of idle time to survive mounting and rejects a sample if the window reconnects to a different process. Only `process_and_shutdown_ms` includes the idle wait after closing the window.

The history probe reads an exported `SessionObservationSnapshot`, projects it and measures initial rendering, cache reuse and expansion. The optional `--strips-output` file includes conversation content. Use a synthetic snapshot for paired runs and compare the full byte streams. Keep both exports outside the repository. The [history buffer](../../ouro/tui/workspace/conversation/buffer.py) indexes rows, the [layout scheduler](../../ouro/tui/workspace/conversation/layout.py) prepares batches and the [renderer](../../ouro/tui/workspace/conversation/renderer.py) produces the strips. Compare preparation, frame and loop latency separately at P50, P95 and P99.

## Welcome screen and typing

```powershell
uv run --frozen --extra themes python -m dev.benchmarks.welcome --frames 60
uv run --frozen --extra themes python -m dev.benchmarks.welcome --frames 300 --size 114 20 --size 200 50 --stages
uv run --frozen --extra themes python -m dev.benchmarks.welcome_input --style quantum-veil --keys 240
uv run --frozen --extra themes python -m dev.benchmarks.welcome_input --pattern alternate --keys 240
uv run --frozen --extra themes python -m dev.benchmarks.welcome_input --style matrix --seconds 300 --motion active --output matrix.json
uv run --frozen --extra themes python -m dev.benchmarks.welcome_input --style quantum-veil --seconds 300 --motion active --output particles.json
```

The particle benchmark covers sampling, shared numerical processing and terminal row encoding across all built-in particle themes and two viewport sizes. Repeat `--size COLUMNS ROWS` to choose viewports. With `--stages`, the sampler and the numerical engine are timed separately. The engine measurement already includes sampling. Reports include dependency versions, sample counts, medians, P95 and P99.

The typing probe mounts the welcome screen and composer in a 160 × 50 true-color viewport by default. It captures Textual composition and ANSI output for Matrix and particle themes. Use `--size COLUMNS ROWS` to change the viewport.

- The default pattern types a block and then deletes it. Use `--pattern alternate` to alternate insertion and deletion.
- With `--seconds`, the producer schedules 30 events per second on an independent clock. Each eight-second cycle inserts 120 characters and deletes them. The duration rounds up to a complete cycle.
- The probe measures paused and active animation in separate processes by default. Use `--motion active` or `--motion paused` to select one.
- Processing latency starts at event creation. End-to-end response latency starts at the scheduled arrival and includes delays from interpreter contention and garbage collection.

Reports include edit time, event-loop lag from a 5 ms ticker, frame intervals through composition and encoding, collection counts by generation and slow collections. Long runs include 30-second windows. Garbage collection uses normal thresholds. Use `--output` for the full JSON and environment. Run `--count-caches` separately to measure FIFO cache construction without mixing instrumentation into latency samples.

Frame timing ends at the output sink. Terminal painting, IME behavior and application draft persistence require separate checks.

## File selection and text wrapping

Use the same directory and key count for both revisions. The [completion flow](../../ouro/tui/workspace/completion.py) supplies file choices to the [composer popup](../../ouro/tui/workspace/composer/popup.py).

```powershell
uv run --frozen --extra themes python -m dev.benchmarks.file_menu C:\Windows\System32 --keys 60
uv run --frozen --extra themes python -m dev.benchmarks.text_wrapping --repeat 15
```

The file menu probe reads the selected directory without changing it or flushing filesystem caches. It loads all candidates in a 100 × 32 headless Textual viewport. It reports median and P95 times for directory reads, candidate construction, opening through refresh, and successive selection changes through refresh. Timing includes layout and refresh scheduling. OS keyboard input and terminal output are outside the measurement.

The wrapping probe uses an 80-column headless viewport and 1,024, 4,096 and 16,384 characters of ASCII or mixed English and Chinese text. It measures Rich wrapping, consecutive editor insertions, backspaces and streaming appends of 32 characters. It checks that the backspaces restore the original text. Peak allocation for wrap offsets is measured separately. Reports include samples, medians and P95. Editing and appending include synchronous document and strip updates. Later layout, terminal paint and IME handling are outside the measurement.

## Manual two-terminal checks

Run the following command in two terminals from the same checkout. Both windows use synthetic data in a shared home. No model credentials are required. The directory persists between runs.

```powershell
uv run --frozen --extra themes python -m dev.benchmarks.session_terminal --home .ouro-dev/manual
```

For long transcripts, start window A with the command below and use the standard command for window B.

```powershell
uv run --frozen --extra themes python -m dev.benchmarks.session_terminal --home .ouro-dev/manual --seed-history 10000
```

Each benchmark session generates two model rounds with one synthetic tool result. Each round starts its own delta count. Use `--deltas` and `--interval-ms` to adjust the duration. With `--deltas 1200`, the two rounds take about 60 seconds plus tool execution, storage and layout time.

Run the scenarios in Windows and POSIX terminals. Press `Ctrl+O` to open the session picker. Type to filter, use the arrow keys to select, and press `Enter` to open or `Esc` to return. To distinguish sessions, press `Ctrl+P` and choose Rename session.

| Scenario | Action | Expected result |
|---|---|---|
| First submission | In A, press `Ctrl+N`, submit `first` and immediately type `draft` without sending it. | The session opens once. The home screen, command menu and queue do not flash. Focus and input height stay stable, and the draft remains. |
| Idle session | After both rounds and the tool finish, submit `second`. | The message appears directly in the transcript. The composer stays stable and editable. |
| Active run | Submit `follow-up` during output. Wait for the follow-up to finish before testing idle submission. | The queue appears below the composer and clears after consumption. The user message appears exactly once. |
| Switching sessions | In A, create `session-1`, `session-2` and `session-3` with `Ctrl+N`. Leave different drafts and switch with `Ctrl+O`. | Drafts remain independent. Each session shows its current output or final state without flashing another session's content. |
| Shared observation | In B, open A's active session. Type in A while scrolling up and resizing B. | Both streams continue. A stays editable. B retains the reading position. |
| Paging and navigation | Open the seeded transcript, scroll to the loaded top, focus the transcript and use PgUp/PgDn. Try `/navigate #1`, `/navigate bottom` and `Alt+Up`/Down. | Earlier pages load automatically and preserve the reading position. Navigation is immediate. Reopening preserves numbering and order without duplicate messages or summaries. |
| Independent lifetimes | Exit B with `Ctrl+Q` while A runs. In A, use `/abort` in one active session. | Closing B leaves A running. Only the selected session stops. Other background runs can complete. |

Record the source revision, OS, terminal and version, Python version, viewport size, data volume, repetitions, results and capture locations. Report first text paint, input echo, animation stalls, scroll jumps and errors. For a failure, record the exact sequence, expected result and observed behavior. Keep manual observations separate from headless timings and latency measurements.

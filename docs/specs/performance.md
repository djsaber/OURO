# Performance measurements

Use controlled workloads to separate storage, model streaming, layout, and terminal drawing. Compare revisions on the same platform with matching dependencies, data, viewport, and cache conditions. Alternate runs and report sample counts, median, P95, P99, and outliers. For a short sample, label the maximum explicitly.

## Engine and storage

Measure paged catalog and history queries separately from loading message bodies. Verify that input admission, consumption, and execution still refer to the same input. Streamed text and reasoning accumulate in memory. Durable writes occur at request, message, tool, and run boundaries. Check that unrelated sessions progress during external waits.

## Terminal workloads

- Startup measures initial feedback, import, mount, and input readiness separately. Record bytecode cache state.
- History uses the same snapshot, theme, date, and width. Compare cold load, reused history, first expansion, and repeated expansion. Verify serialized strip content.
- Typing measures input events, paint latency, loop delay, and garbage collection with and without welcome animation. Check for dropped keys and focus changes.
- Navigation exercises rapid theme and session changes. Verify that delayed results and saved drafts belong to the selected target.
- File selection separates directory reads, filtering, and visible row drawing. Record directory size and key sequence. Skill discovery covers cold scans, reuse, and source changes.

## Interpretation

With a 1 ms loop probe, controlled reference targets are P99 delay at or below 16 ms and maximum delay at or below 32 ms. The reference P95 for key-to-editor update is 50 ms. Timer resolution, frame cadence, first imports, and competing processes can affect the tails. Measure real drawing, copying, and scrolling in the target terminal. The workload scripts live in `dev/benchmarks/`.

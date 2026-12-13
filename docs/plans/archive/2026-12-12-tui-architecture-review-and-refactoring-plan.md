# Terminal architecture review and refactoring plan

Reviewed on 2026-12-12 against `f96f91b`. Archived on 2026-12-13. The review covered `ouro/tui/`, the optional theme package, terminal tests, and performance workloads.

## Baseline

| Measure | Value at review |
|---|---|
| Terminal source | 121 files and 32,284 lines |
| Python files at the package root | 37 |
| `OuroTuiApp` | 5,561 lines, 216 methods, 90 instance attributes |
| `TuiController` | 2,214 lines, 164 methods, 27 instance attributes |
| Files over 600 lines | 11 files totaling 15,721 lines |
| Feature and menu code | 10,089 lines |
| Direct test accesses to private application state | 737 accesses to 92 attributes |
| Package dependency cycles | Three groups |

The application combined startup, navigation, input, stream consumption, display preferences, and menu workflows. The controller mixed remote operations with local configuration. View models translated fields that were already available from the engine. Repeated forms and asynchronous refresh code increased the number of places affected by routine changes.

The review traced cycles between commands and menus, the composer and controller, and conversation state and projection. It also found that the history widget combined row indexing with presentation and pointer interaction.

## Behavior to preserve

- The early terminal frame and the Textual 8 rendering path had separate startup requirements. Composition fragments needed a bounded lifetime. Invalidating input caches needed to release reference cycles.
- Long history used cumulative row offsets and binary search. Scrolling could reuse existing layouts. Completed reasoning could transfer its prepared wrapping directly to history.
- The composer treated attachments and skill selections as atomic elements. Drafts, selection, undo, and command completion depended on their identity and order.
- `WelcomeStyle`, `WelcomePage`, and `ThemePackage` defined an external extension contract. Switching a style had to preserve the active input surface and draft.

## Proposed responsibilities

The application root would contain only package initialization, a lightweight entry point, and window assembly. The plan grouped the supporting code by responsibility.

- `terminal/` would own startup handoff, platform drivers, clipboard access, strip composition, text wrapping, display tokens, and styles.
- `runtime/` would own typed engine data, decoding, stream projection, status, preferences, and state without importing Textual.
- `ui/` would own generic choices, editors, forms, and reusable widgets. Help would receive data from its caller.
- `workspace/` would own the composer, conversation, pending interactions, welcome pages, commands, and session navigation.
- `workflows/` would implement provider, setting, plugin, task, transfer, and session operations through a small host interface.

The engine client would own live access to sessions, runs, input, approvals, tasks, plugins, MCP, and usage. Local static settings and offline administration would remain in the terminal process. The root would compose both access paths without duplicating their operations.

## Key design choices

`LatestRunner` would replace six copies of lock, task, and pending flags. It would run one operation at a time, remember a pending rerun, and use a revision to reject stale results. Closing the owner would cancel outstanding work.

`FieldSpec` would describe field type, visibility, grouping, choices, and help. `FormScreen` would manage values, masking, basic validation, save, and cancellation. Menu updates would retain existing widgets and redraw only affected rows.

`HistoryBuffer` would own entries, cumulative line indexes, fold state, tool lookup, and dirty ranges. The widget would retain viewport interaction. The renderer would own measured layouts and reusable strips.

`HostClient` would expose session and configuration gateways. Frozen, slotted records would use engine field names directly. Stream decoding would preserve incremental text buffers and bounded tool argument tails.

## Rollout

1. T1 established baseline measurements, terminal adapters, dependency checks, and asynchronous request coalescing.
2. T2 separated remote operations from local settings and removed redundant model translation.
3. T3 introduced generic UI controls and declarative forms, moved configuration workflows, and removed package cycles.
4. T4 grouped workspace behavior, separated history indexing, and reduced the application to assembly and event handling.
5. T5 reviewed coordinator cohesion, constructor size, public test entry points, documentation, and distribution checks.

The review favored testing a complete user action or a state transition. Recreating retired private application attributes solely to preserve old tests would have hidden dependencies.

## Evaluation

The original proposal targeted at most 21,000 terminal lines, 500 lines and 25 methods in the application, and three root Python files. The final review prioritized cohesive workflows and short constructors over the aggregate line target. It also checked for dependency cycles, Textual imports in the runtime, and business dependencies in generic UI code.

Performance measurements covered startup, history, welcome animation under input, wrapping, and file selection. The comparison included P95 and P99 latency, garbage collection, event-loop delay, and serialized history strips. The proposal's coverage target was 85%. These historical figures describe the review criteria.

The original directory sketches, estimates, and implementation notes are available in the repository history.

```bash
git show adfd0a6:docs/plans/archive/2026-12-12-tui-architecture-review-and-refactoring-plan.md
```

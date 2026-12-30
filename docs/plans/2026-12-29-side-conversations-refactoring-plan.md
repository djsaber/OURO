# Side conversations and cross-session context refactoring plan

Baseline commit: `9d1b09b`.
Authoritative design references: [Design philosophy](../design/philosophy.md) · [Side conversations and cross-session context](../design/side-conversations.md).

All five stages are implemented. See the [session guide](../guides/sessions.md), [input contract](../specs/model-input.md#session-references) and [read tool contract](../specs/tools-and-interactions.md#reading-other-sessions).

## 1. Problem background

A short steering instruction in a side conversation once appeared with an unrelated main conversation reply inside the user message. The queue preview showed only the authored text. This incident establishes a regression invariant across hosts. The queue, transcript, editor and model must agree on what the user wrote. Context belongs in separate records produced at consumption time.

## 2. Design philosophy and target model

Guided by first principles, Occam's razor, and [OURO's design philosophy](../design/philosophy.md):

- **Minimal harness restrictions:** Within the user's authorized scope, avoid narrow workflow restrictions that become shackles as models improve. A side conversation remains a full, persistent, independent session (full workspace tools, independent queues/steering, approvals, unattended mode, and compaction)—not a stripped-down read-only overlay.
- **Topology, not capability, distinguishes `/btw` from `/fork`:**
  - `/btw` creates a side conversation attached to its main conversation in a **flat, one-level star topology** (no nested side-of-side conversations and **no child-agent delegation** from side conversations). All multi-agent delegation stays anchored to the main conversation or an independent `/fork`.
  - `/fork` creates a permanently detached standalone conversation. Both evolve independently without forced complementarity.
- **Zero silent history pushing:** Completely eliminate automatic main-to-side transcript pushing on view switch.
- **Unified, engine-owned cross-session context exchange** (structurally isomorphic to OURO's `@file` + `Read` model):
  1. **Generic read-only cross-session tools (`ListSessions` + `ReadSession`):** General-purpose, static built-in tools usable across sessions (and programmatic tool calling), **excluded from approval control** (never prompting or invoking approval review across any approval mode). Reading defaults to progressive concise detail (complete committed exchanges only, omitting private reasoning, incomplete streams, harness noise, and inherited side prefixes) with on-demand drill-down, and preserves main-session prompt cache stability.
  2. **Explicit related-session references (`@session`):** User-initiated push scoped to related sessions (main ↔ side, sibling sides). Resolved by the local engine at input consumption time into an **independent harness context record** (never mutating user prose) containing a bounded incremental preview and session identity pointer for `ReadSession` drill-down.
  3. **One-way lightweight update notices (main → side only):** The main conversation stays **absolutely clean** with zero automatic notices from side conversations. Side conversations receive a single edge-triggered, metadata-only structural notice at user-input consumption boundaries when the main conversation has newly committed progress (suppressed if the user already referenced the main session in that turn, and never carrying message body text).
- **Dual active-history watermarks (no separate mutable cursor table):** Per-target content-delivered and metadata-notified watermarks are derived purely from the receiving session's active (post-compaction) canonical history and lineage baseline. This guarantees incremental, zero-duplication delivery across repeated `@session` references, mixed `ReadSession` + `@session` usage, concurrent queued/steering inputs, `/edit` rollbacks, compactions, and forks.

---

## 3. Architectural boundary: OURO core framework vs. TUI frontend

Strict decoupling between the core framework and the TUI frontend is a mandatory invariant of this refactor:

| Layer | Owns | Must NOT own |
|---|---|---|
| **OURO Core Framework** (`kernel`, `serialization`, `app`, `tools`, `adapters`, `server`, `cli`) | Lineage and flat topology enforcement (including disallowing side delegation); active-history watermark derivation; `ListSessions` and `ReadSession` capabilities; engine-time `@session` reference admission, incremental preview generation, and independent harness frame emission; one-way side update notices; graceful concurrency and history-rewrite handling; HTTP/CLI surface parity. | Any dependency on TUI navigation, focus, or window view state. |
| **TUI Frontend** (`ouro/tui`) | Composer `@session` picker (scoped to related sessions) and chip editing; per-session draft persistence; clean `@title` badges in queue and transcript; lossless `/edit` element restoration; flat navigation rendering; optional harness-message inspection. | Any cross-session delivery state, history reads on focus changes, or edits to authored text. |

All existing repository architectural boundary rules (`dev/architecture/refactor_boundaries.py`, `dev/architecture/core_metrics.py`, `dev/architecture/tui_metrics.py`) must remain green with zero new boundary violations.

---

## 4. Completed removal checklist

- The terminal retains presentation state, draft elements and target identities only.
- The session catalog and input endpoint cover selection and submission. No dedicated progress endpoint or transcript transfer DTO is needed.
- Forking and editing use canonical input receipts. Navigation follows a single main conversation and its direct peers.
- [Engine tests](../../tests/app/test_session_exchange.py) and [terminal tests](../../tests/tui/app/test_session_references.py) cover these boundaries.

## 5. Implementation stages and acceptance criteria

### Stage 1: Legacy removal and flat topology enforcement (Core + TUI cleanup)

**Problem & goal:** Keep the user message intact and enforce the flat topology at the framework boundary.

**Requirements:**
- Keep context delivery in the engine and apply the removal checklist in Section 4.
- Enforce flat side-conversation topology in the framework:
  - Creating a side conversation from an existing side conversation attaches as a sibling under the owning main session (no nested side-of-side).
  - Side conversations cannot spawn delegated child agents through either model tool calls or host delegation entry points, and child-delegation tools are not offered to side conversations.
- Clean up obsolete TUI side-subagent navigation special-cases so the flat topology (`sides | main | subagents`) is reflected consistently.

**Acceptance criteria:**
- Zero references remain to removed legacy sync symbols, routes, DTOs, or orphaned fields.
- User messages and steering inputs (`Ctrl+G`) in side conversations commit exact user text with zero injected prefixes across storage, queue preview, transcript, `/edit`, and model requests.
- Side conversations cannot delegate to child agents; main conversations and independent forks retain full delegation capability.
- All remaining unit/integration tests and static/architecture checks pass.

---

### Stage 2: Active-history watermarks and generic session reading tools (Core framework)

**Problem & goal:** Establish the engine-owned, history-derived watermark model and generic cross-session read capabilities without coupling them to `/btw` or TUI.

**Requirements:**
- **Dual watermark derivation:** Derive content-delivered and metadata-notified watermarks per target session solely from the receiving session's active (post-compaction) canonical history and lineage baseline (no separate mutable cursor table).
  - Handle initial lineage baselines (side reading main starts after fork boundary; main reading side skips inherited prefix).
  - Handle target history rewrites/edits gracefully without raising blocking conflict errors.
  - Handle `/edit` truncation, compaction boundaries, and `/fork` inheritance accurately.
- **Generic built-in tools (`ListSessions` and `ReadSession`):**
  - Register both as static, read-only built-in capabilities available uniformly across sessions (and compatible with programmatic tool calling), ensuring opening a side conversation never alters the main conversation's standing prompt prefix or tool catalog.
  - **Excluded from approval control:** Both tools execute without approval prompts or approval review across all approval modes (`ask`, `review`, `full_auto`, unattended).
  - `ListSessions` supports discovering related sessions by default (`related`), as well as broader `workspace` and `all` home scopes with lightweight metadata (identity, title, relationship, live status, committed progress) and basic filtering/limits.
  - `ReadSession` reads only committed complete exchanges (never incomplete streams or open tool exchanges), reports target live status, defaults to concise progressive detail (user prompts, public assistant replies, single-line tool summaries; excluding private reasoning, internal harness messages, and inherited side prefixes), supports full detail and explicit range pagination on demand, and defaults to unread incremental progress using the content-delivered watermark when no range is specified.
  - Independent forks own their copied exchanges, including after the source is removed.
  - Contiguous reads advance the content-delivered watermark.

**Acceptance criteria:**
- `ListSessions` and `ReadSession` work reliably from main sessions, side conversations, forks, CLI, and `RunCode`, with zero approval prompts in all approval modes.
- Main conversation's prompt prefix and tool definitions remain byte-identical before and after opening `/btw`.
- Reading concurrently running sessions, empty sessions, inherited-prefix side sessions, and edited/truncated sessions behaves cleanly and predictably.

---

### Stage 3: One-way side update notices and engine-owned `@session` consumption (Core framework)

**Problem & goal:** Deliver the remaining two engine-owned cross-session channels—one-way metadata hints for side conversations and explicit `@session` references—with strict zero-duplication guarantees.

**Requirements:**
- **One-way lightweight update notices (main → side only):**
  - Evaluated strictly in the engine at user-input consumption boundaries (follow-up and steering inputs), never between internal tool steps of an active run.
  - Active **only in side conversations** observing their owning main conversation; main conversations receive **zero** automatic notices from side conversations.
  - Emitted as an independent harness context message containing **structural metadata only** (main session identity, live status, new committed range or history-edited notice)—never raw message text.
  - Strictly edge-triggered against the metadata-notified watermark (zero repetition when main has not progressed) and suppressed on any turn where the user explicitly referenced the main session.
- **Explicit session references (`@session` core contract):**
  - Extend the canonical input contract (parallel to file references) to accept explicit references to related sessions, usable from TUI, server API, and CLI.
  - Validate that referenced sessions belong to the current session's related group (main ↔ side, sibling sides).
  - Resolve snapshots inside the engine at **input consumption time** (covering single inputs, queued inputs, steering inputs, and multi-input batches) and commit them as a **distinct harness context record** paired with the user message—never modifying the user's authored text.
  - Deliver a bounded incremental preview covering only exchanges committed after the content-delivered watermark (reusing an active summary when available or preserving opening intent and latest outcome, with explicit omission info and target `session_id` pointer for `ReadSession` drill-down).
  - When no new messages were committed since the last content-delivered watermark, emit only a compact pointer acknowledgement without repeating prior text.
  - When the target history was edited/rewritten since the prior watermark, note the revision gracefully and deliver a fresh bounded preview without failing the input.
  - Advance both content-delivered and metadata-notified watermarks upon consumption; committed previews remain self-contained even if the target session later changes, is archived, or is trashed.

**Acceptance criteria:**
- Main conversations never receive automatic update notices regardless of side-conversation activity.
- Side conversations receive a single metadata-only notice when main advances, zero notices on unchanged subsequent turns, and suppressed notices when `@main` is attached.
- Repeated `@session` references, `ReadSession` followed by `@session`, and concurrently queued/steering `@session` inputs produce **zero duplicate content** and preserve clean user text.
- `/edit` rollback rewinds watermarks; compaction resets active verbatim visibility cleanly; target edits, concurrent runs, and target deletion are handled gracefully.

---

### Stage 4: TUI `@session` experience and presentation polish (TUI frontend)

**Problem & goal:** Expose explicit related-session referencing in the TUI with full parity alongside `@file` and `@skill`, keeping the TUI strictly presentation-only.

**Requirements:**
- Add `@session` to the composer reference system, presenting **only related sessions** for the current conversation (in main: its side conversations; in side: its main conversation and sibling side conversations), with clear titles and status indicators.
- Support full composer element behavior: inline chip handling, draft retention across session switches and restarts, clean `@title` badges in `QueuedInputPanel`, steering (`Ctrl+G`) submission, clean transcript presentation (reference label attached to user message, harness update/reference records hidden by default and inspectable via harness-message display or `/context`), and lossless restoration on `/edit`.
- Keep all cross-session resolution, preview slicing, and watermark tracking out of `ouro/tui/`.

**Acceptance criteria:**
- End-to-end TUI tests cover: referencing `@side` from main (normal follow-up and `Ctrl+G` steering), referencing `@main` and sibling sides from a side session, repeated references without UI text corruption, `/edit` restoration, draft persistence, and queue display.
- `ouro/tui/` contains zero cross-session sync state or message-content splicing.
- TUI boundary and metrics checks pass cleanly.

---

### Stage 5: Documentation synchronization and full-system verification

**Problem & goal:** Keep specifications, architecture guides, user guides, and automated quality gates completely consistent with the refactored codebase.

**Requirements:**
- Update affected docs under `docs/specs/`, `docs/architecture/`, and `docs/guides/` (documenting `ListSessions`, `ReadSession`, `@session`, one-way side update notices, and flat side topology without child delegation).
- Ensure [docs/design/side-conversations.md](../design/side-conversations.md) remains aligned with the delivered behavior.

**Final verification gates:**
- Full lint, formatting, and type checks (`ruff check`, `ruff format --check`, `mypy`).
- Architecture and metrics checks (`dev/architecture/refactor_boundaries.py`, `python -m dev.architecture.core_metrics --baseline HEAD`, `python -m dev.architecture.tui_metrics`).
- Full test suite (`pytest`) passing with new regression coverage across kernel, app, tools, server, CLI, and TUI.

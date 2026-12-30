# Side conversations and cross-session context

While an agent works through a long investigation or implementation in the main conversation, a user often wants to ask a side question, prototype an alternative approach, or investigate a parallel lead without interrupting or cluttering the main thread. Later, the user may want conclusions from that parallel work brought back into the main conversation, or want the side conversation to take account of new developments in the main thread.

OURO starts from a minimal-restriction philosophy: within the user's authorized scope, the harness should avoid encoding narrow workflow assumptions that lose value as models improve and eventually constrain autonomous action. Rather than building a stripped-down "side mode," OURO treats a side conversation as a full, independent session connected to its main conversation only through **flat relational topology** and **deliberate, engine-owned cross-session context exchange**.

## Give side conversations the same autonomy as primary sessions

Restricting side conversations to single-turn, tool-free, or read-only overlays simplifies one narrow scenario—asking a quick question—at the cost of turning the harness into a barrier the moment a question grows into a code lookup, a prototype, or a parallel development track. Forcing users to recreate context elsewhere when a side question becomes real work breaks flow and duplicates effort.

OURO runs a side conversation through the same local execution model as any primary session. It owns its own persistent history, uploaded files, tool execution, queued and steering inputs, approval and unattended settings, and compaction. One side conversation can answer a brief question, explore an independent prototype, or collaborate alongside the main conversation—how it is used belongs to the user and the model rather than a hardcoded harness policy.

A side conversation is distinct from a delegated child agent. A child agent carries out a bounded assignment on behalf of a parent run, and the parent remains accountable for the result. A side conversation is a user-directed peer with its own independent goals and interaction loop.

## Separate side conversations from forks by topology, not capability

Because a side conversation carries no artificial workflow restrictions on reading, editing, or running tools, the difference between a side conversation and an independent fork lies in **relationship and lifecycle**, not in tool permissions:

- **Side conversation:** Starts from a consistent snapshot of the main conversation's committed history—even while the main conversation is actively running—and remains linked to it. Side conversations stay grouped under their main conversation in a flat, one-level star topology for quick switching, stay tucked under the main conversation in session browsing, share tree transfer and removal lifecycles, and can exchange context with related sessions. To keep the session tree flat and easy to reason about, a side conversation neither nests child side conversations nor delegates to child agents: opening another side conversation from inside an existing side conversation joins that same flat group under the main conversation, while child delegation stays anchored to the main conversation or an independent fork.
- **Independent fork:** Starts from a copied snapshot of history and attachments, then detaches permanently as a standalone conversation with its own top-level identity, lifecycle, and no ongoing relationship to the source.

Neither feature is designed merely as a complement to the other; each evolves on its own terms and users choose whichever topology fits their work.

In a side conversation's transcript view, OURO hides the inherited history prefix by default so the screen stays focused on the side dialogue, while the full inherited context remains available to the model.

## Replace silent history syncing with deliberate context exchange

Copying the main conversation's committed history at creation gives a side conversation an immediate shared starting point. Once the two conversations diverge, automatically pushing every new main-session turn into the side conversation—for example, whenever the user switches views—creates fundamental problems:

- **Context pollution and hijacked intent:** The harness cannot know whether new turns in the main conversation relate to what the side conversation is currently doing. Silently prepending unrelated main-session exchanges inflates context, dilutes model attention, and can drown out a brief steering instruction.
- **UI-coupled state and races:** Triggering synchronization from window navigation ties canonical conversation context to transient view focus, causing duplicate deliveries, stale payloads, and inconsistencies across multiple windows, queued inputs, and non-interactive hosts.
- **Corrupted attribution:** Blending copied transcript text into a user-authored message distorts both what the model sees as user intent and what the user sees when reading or editing their own prompt.

OURO therefore **never silently injects raw history** across conversations. After creation, cross-session context moves only through three complementary, engine-owned mechanisms that mirror how OURO handles workspace files (explicit references paired with on-demand reading):

| Channel | Initiator | Direction | What enters the receiving conversation |
|---|---|---|---|
| **Session discovery and reading** | Agent (on demand) | Any readable session in the home | Progressive, paginated committed excerpts chosen by the model |
| **Explicit session reference** | User (in input) | Related sessions (main ↔ side, sibling sides) | A distinct context record with a bounded incremental preview and session identity |
| **Lightweight update notice** | Local engine (edge-triggered) | Main → side only | One concise structural notice of new committed main-session activity, without message text |

## Provide general-purpose session discovery and reading

Reading another conversation is useful well beyond side conversations—for comparing parallel explorations, consulting earlier investigations, or coordinating future multi-session workflows. Rather than tying session reading to side-conversation plumbing, OURO exposes it as a pair of general-purpose, read-only capabilities:

- **Session discovery** (`ListSessions`) Lets the agent list available sessions with lightweight metadata—identity, title, relationship to the current conversation, execution status, and committed progress—defaulting to the current related session group while supporting broader workspace or home queries when needed.
- **Session reading** (`ReadSession`) Lets the agent inspect committed history from a chosen session by range or from its latest unread boundary.

Three design choices keep this capability fast, clean, and safe for model context:

- **Progressive detail by default:** Reading returns a concise view first—user prompts, public assistant replies, and single-line summaries of tool activity—while omitting private reasoning, incomplete partial streams, internal harness notices, and the main history inherited by a side conversation. An independent fork owns its copied history. Other sessions can read it after removal of the source. The agent can request fuller tool details or different ranges only when they matter, preventing a single read from flooding the context window.
- **Excluded from approval control:** Discovering and reading local sessions within the same home mutates nothing externally and is never gated by approval prompts or review, keeping autonomous lookup frictionless across all approval modes.
- **Prompt cache neutrality:** Session discovery and reading stay statically available in the standard tool set rather than appearing dynamically when a side conversation is created, so opening or working in a side conversation never invalidates the main conversation's warm prompt cache.

## Keep the main conversation clean and make references explicit

The main conversation remains completely free of automatic notifications from its side conversations. Exploratory detours stay isolated until the user deliberately brings their findings back—or explicitly asks the main agent to inspect a side conversation.

When the user wants results from a side conversation in the main conversation, or wants to feed recent main-session developments directly into a side conversation (including when steering a running session), the user attaches an **explicit session reference** from the related session group alongside their message:

- **Separate evidence, untouched user prose:** At input consumption time, the local engine records the referenced session's snapshot as a distinct, inspectable context entry paired with the user's message. User prose stays completely separate; transcripts display a clean reference label rather than raw excerpts, and editing the message restores the reference cleanly.
- **Bounded preview with a drill-down pointer:** Dumping an entire long conversation verbatim can exhaust the receiving context window, while forcing a hidden intermediate model summarization call adds latency, cost, and lossy judgment before the receiving agent even sees the user's question. Instead, OURO delivers a bounded preview of the target's new exchanges—reusing an existing summary when one is active, or preserving opening intent and recent conclusions—together with the target session identity so the receiving agent can inspect omitted details on demand through session reading. Short side conversations fit whole and resolve in a single turn; long ones never overwhelm the receiving conversation.

## Signal main-session progress to side conversations without leaking content

Pure on-demand reading has one blind spot: when a side conversation collaborates alongside an active main thread, the model in the side conversation may not realize that the main thread has moved forward unless the user says so explicitly.

OURO closes this gap with a **one-way, edge-triggered metadata notice**:

- **Side conversations only:** Only a side conversation receives automatic update notices about its main conversation. The main conversation never receives automatic notices from side conversations.
- **Metadata only, never message text:** The notice reports only structural facts—the main conversation's identity, execution status, and the newly committed sequence range—so unrelated main-session prose cannot distract the side agent. The model decides from the user's current request whether reading those updates is worthwhile.
- **Edge-triggered at user-input boundaries:** The local engine evaluates update notices when consuming user input (ordinary follow-ups or steering), not between internal tool steps of an autonomous run. Once a new range has been announced, subsequent turns emit nothing unless the main conversation commits further progress. If the user already attached an explicit reference to the main conversation in the same turn, the redundant notice is suppressed.

## Track incremental progress from active history, not side state

When a user references the same related session more than once—or when an agent reads it autonomously and the user later references it again—re-delivering previously seen turns wastes tokens and blurs what actually changed.

OURO avoids duplicate delivery through two distinct watermarks per target session, both **derived directly from the receiving session's active (post-compaction) canonical history** rather than stored in separate mutable side state:

- **Content-delivered watermark:** Tracks the latest target boundary whose substance has already entered the receiving session's active context. It begins at the last shared message still present in the receiving history and advances through committed session-reference records and contiguous session reads.
- **Metadata-notified watermark:** Tracks the latest target boundary already announced by an update notice. Content delivery advances both watermarks; an update notice advances only the notification watermark, preventing repeated alerts without falsely marking unread messages as delivered.

Deriving both watermarks from active canonical history keeps all session operations coherent without extra synchronization machinery:

- **Incremental references with zero duplication:** Subsequent explicit references deliver only newly committed exchanges since the content-delivered watermark. If nothing new has been committed, OURO emits only a lightweight pointer noting that no new messages arrived and reminding the model it can still read earlier history if needed.
- **Unified across queues and hosts:** Because previews and watermarks resolve inside the local engine at consumption time, multiple queued or steering inputs referencing the same session settle sequentially without repeating content across windows or CLI runs.
- **Automatic alignment with edit, compaction, and fork:** Undoing a message that carried a reference automatically rewinds the watermark; compaction naturally reflects when earlier excerpts are no longer verbatim in the active window; and branching a conversation preserves the exact boundaries its history already observed.

## Handle concurrency and history rewrites gracefully

Main and side conversations can run at the same time, and users can edit either history independently. Cross-session exchange therefore obeys three resilience rules:

- **Committed complete exchanges only:** Both explicit references and autonomous reads observe only committed messages belonging to complete tool exchanges—never in-flight streamed fragments or open tool requests. Each observation reports the target's live status (such as running or idle) so the model does not mistake ongoing work for a finished answer.
- **Graceful recovery after history edits:** If a target session's history is truncated or edited after a prior watermark, OURO never blocks the receiving session with a hard conflict error. Instead, it notes that the target history was revised and falls back to the target's updated committed boundary or a fresh bounded preview so work continues uninterrupted.
- **Self-contained historical evidence:** Once consumed, a session-reference preview belongs to the receiving session's canonical record. It remains inspectable and portable even if the target session later changes, is archived, or is moved to the trash.

## Limits and trade-offs

- **Flat session topology excludes sub-trees under side conversations:** Disallowing nested side conversations and child-agent delegation from within a side conversation keeps navigation, approvals, and tree lifecycle anchored to a single level under the main conversation. Work that requires delegating to child agents belongs in the main conversation or an independent fork.
- **Shared workspace contention stays with the user:** Giving side conversations full autonomy means a main conversation and its side conversations can edit files in the same workspace concurrently. OURO isolates their histories, approvals, and uploaded resource copies, but does not impose separate worktrees or filesystem sandboxes by default.
- **Main conversations do not auto-track side progress:** Keeping the main conversation strictly free of automatic update notices means side-conversation findings never reach the main thread unless the user explicitly references them or asks the main agent to look.
- **Metadata notices trade one read round-trip for context purity:** Replacing automatic content injection with a structural notice plus autonomous pull costs an extra tool call when a side agent actually needs main-session text, in exchange for clean steering, predictable token usage, and zero silent distraction from unrelated topics.
- **Bounded previews trade upfront completeness for context safety:** Referencing a very long session delivers only a bounded incremental slice immediately; inspecting omitted middle turns or raw tool outputs requires an on-demand read by the model.
- **Approval-free cross-session reading assumes a trusted local home:** Allowing session discovery and reading without approval prompts keeps cross-session collaboration smooth, assuming all conversations in one OURO home belong to the same user trust boundary. Users who need strict separation between projects or data should keep separate homes.

# Design philosophy

An agent harness outlives the models it wraps. Capabilities that seem essential to steer today's models—rigid turn scripts, special-cased tool choreography, or narrow single-purpose interaction modes—lose value as models grow more capable and eventually turn into constraints that block legitimate work.

OURO's central design philosophy is to **support autonomous agent action with minimal harness restriction within the space the user authorizes**. Rather than micromanaging how a model reasons or encoding fragile workflow assumptions into the core, OURO focuses on three enduring responsibilities: supplying **lean, necessary context**, enforcing **explicit user-owned boundaries**, and providing a **smooth, reliable local runtime**.

## Favor autonomy over prescriptive harness rules

When a model struggles with planning, coordination, or tool selection, it is tempting to build fixed state machines, narrow capability restrictions, or hidden heuristics into the harness. Those rules may improve a demo today, but every non-core constraint accumulates coupling and assumes the harness knows better than future models and users.

OURO treats the harness as an enabling substrate rather than a script writer:

- **Avoid artificial restrictions on general primitives.** A side conversation runs with the same autonomy and persistence as any primary session instead of being locked into a stripped-down ask-only mode. Optional workflows such as planning or persistent goal pursuit live as composable extensions rather than permanent restrictions baked into the core.
- **Let the model decide when judgment is required.** Where a task calls for investigation, reading related context, or judging progress against the user's objective, OURO gives the model clear capabilities and lets it choose how to proceed rather than forcing rigid pre-processing steps.
- **Prefer subtraction when models improve.** If a harness layer exists only to compensate for a temporary model limitation, it should remain isolated at the edge where it can be simplified or removed without rewriting core contracts.

## Supply lean, intentional context

Model context is finite, expensive, and sensitive to noise. Stuffing every instruction, file, or adjacent conversation into every request degrades attention, accelerates compaction, and wastes tokens. Silently injecting background material behind the user's back is worse: it can pull the model off intent and obscure why an answer went astray.

OURO treats context curation as deliberate, progressive disclosure:

- **Keep standing context small and load detail on demand.** Recurring rules stay concise in project instructions; occasional procedures remain discoverable as skills loaded when relevant. Files, related conversations, and tool outputs arrive as bounded previews or concise summaries with clean paths to inspect deeper evidence only when needed.
- **Isolate intermediate work from the main thread.** Programmatic tool execution and delegated child agents keep verbose exploratory steps out of the main conversation while returning focused conclusions and preserving detailed records for inspection.
- **Protect prompt prefix stability.** Stable standing instructions, static capability definitions, and append-only conversation history let model services reuse cached prefixes across turns and newly opened side conversations rather than repeatedly paying to reprocess unchanged context.

## Keep sovereignty and trust with the user

Minimal restriction on how the model *reasons* never means weakening the user's *authority* over external effects, trust boundaries, or spending. Autonomy operates strictly inside the scope the user defines.

OURO enforces clear separation between agent initiative and human authority:

- **Separate objective facts from subjective policy.** Tools declare what kind of external effect they have; users decide what level of confirmation or autonomy they tolerate. Tool authors, plugins, and remote servers never self-grant permission to mutate state or bypass user policy.
- **Never apply silent or stale consent.** Enabling a plugin is distinct from installing it; trusting remote tool annotations requires an explicit choice; switching accounts or models never quietly redirects charges. Approvals, destructive edits, and tree deletions bind to the exact target and scope the user reviewed—if state changes underneath, OURO asks again.
- **Keep intent separate from permission and presence.** Asking the user which outcome they want, asking permission to run a state-changing action, and deciding whether a human is currently present to answer are independent choices and are never conflated into a single switch.

## Preserve canonical evidence and expose uncertainty

An autonomous runtime that runs asynchronously, compacts long histories, or recovers after a crash must remain trustworthy when something goes wrong. Guessing after an interruption or blurring raw observations with later interpretations destroys that trust.

OURO builds every workflow on durable, inspectable canonical records:

- **Keep evidence intact and attributable.** Tool requests stay paired with their replies, attachments and explicit session references remain distinct from user prose, and usage stays tied to the exact request that incurred it.
- **Distinguish attempted, confirmed, and delivered.** Recording that an action began is different from knowing its outcome, and finishing delegated work is different from delivering its findings. When an interruption leaves an external effect uncertain, OURO surfaces the uncertainty rather than silently repeating the action.
- **Separate source facts from projections and judgment.** Original messages survive compaction summaries, original usage measurements survive billing adjustments, and canonical dialogue stays independent of provider-specific continuation state so conversations remain inspectable and portable across model changes.
- **Make the model's view inspectable.** Because summaries, media projections, and harness notices mean the model may see something different from the raw chat transcript, users can always inspect what actually informed a decision.

## Anchor durable work to one local owner

Conversations, files, approvals, and schedules belong to the user's machine and outlive any individual terminal window or model session.

OURO enforces a strict local-first ownership boundary:

- **One engine owns canonical state and execution.** Accepting input, queuing and steering turns, enforcing authorization, deriving cross-session watermarks, advancing schedules, and managing plugin lifetimes all belong to the shared local engine—never to transient window memory.
- **Clients stay thin and interchangeable.** Terminal windows, one-off commands, and future graphical hosts observe the same canonical work without racing to execute it or inventing divergent semantics. Closing a window never silently discards accepted work; opening another never duplicates it.
- **Keep homes and workspaces distinct.** Separating the user's local data home from project directories preserves settings and history across checkouts while letting users create separate homes whenever they need strict isolation.

## Compose orthogonal primitives through uniform contracts

Complexity compounds when unrelated concerns are fused into one feature or when the core branches on special cases for specific tools, workflows, or conversation kinds.

OURO favors small, orthogonal building blocks unified under shared contracts:

- **Decouple choices that change independently.** Schedule definition stays separate from each execution occurrence; approval mode stays separate from unattended presence; session topology stays separate from session capability; reusable procedures stay separate from the user's goal in a particular request.
- **Route every capability through one contract.** Built-in tools, plugin tools, MCP tools, native calls, programmatic calls, and delegated sessions flow through the same authorization and execution pipelines rather than special-cased branches.
- **Prefer general primitives over bespoke plumbing.** When a capability such as reading another session or referencing an external artifact applies across workflows, OURO models it once as a general primitive rather than tying it to a single feature.

## Optimize for uninterrupted flow

Safety and rigor fail in practice if the runtime feels sluggish, noisy, or obstructive—friction pushes users either to turn off safeguards altogether or to work around the agent.

OURO treats responsiveness and clarity as core architectural requirements:

- **Keep the user in motion.** Immediate startup feedback, non-blocking live output, per-session preserved drafts, queued follow-ups, mid-run steering, and parallel side conversations let users direct work without waiting on unrelated steps.
- **Eliminate redundant interruptions.** Safe read-only inspection and workflow controls run without approval prompts; approvals interrupt only when risk or explicit user policy requires human judgment.
- **Degrade gracefully on change or failure.** Interrupted runs preserve partial evidence and drafts, edited histories recover without stranding related conversations, and unavailable services leave local history readable and actionable.

## Evaluate future changes against model progress

When proposing a new feature, rule, or restriction in OURO, judge it against four questions:

1. **Will this constraint age well?** If a stronger model would make the rule unnecessary or obstructive, keep it out of the core—or replace it with a cleaner primitive or context signal.
2. **Does it keep context lean and intentional?** Avoid silent payload injection, redundant prose, or dynamic mutations that break prompt caching.
3. **Does it preserve clear ownership and inspectable evidence?** Canonical decisions belong in the local engine, and the user should always be able to inspect what the model saw and what the system executed.
4. **Does it respect orthogonal boundaries?** Keep capability, policy, presence, topology, and workflow separate so each can evolve without entangling the rest.

## Limits and trade-offs

- **No heavy scaffolding for weak models:** By refusing to encode elaborate scripted workflows or rigid step-by-step guardrails in the core, OURO depends on the selected model's own reasoning quality and gets noticeably stronger as models improve—at the cost of not papering over weak model judgment with hardcoded choreography.
- **User authority instead of invisible sandboxing:** OURO governs authorization, scope binding, and local ownership clearly, but does not pretend to replace operating-system or container isolation when the user approves arbitrary commands or runs parallel sessions in one workspace.
- **Explicit evidence over silent convenience:** Asking again when scope changes, stopping on uncertain external outcomes, and requiring deliberate cross-session references can add an occasional confirmation or extra model step, traded deliberately for predictability, auditability, and zero silent corruption.
- **Small core means some specialized workflows stay external:** Domain-specific review processes, custom summarization strategies, and specialized integrations belong in plugins, skills, or MCP servers rather than expanding the core engine for every niche workflow.

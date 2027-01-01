# Tools, permissions, and interaction

A tool definition describes its name, arguments, capability effect, and batch behavior. Each call has a `batch_id`, a `tool_call_id`, an `attempt`, and an ordering key `seq`. The engine records the start separately from the outcome so recovery can identify uncertain external effects.

## Programmatic tool calling

Programmatic tool calling (PTC) is disabled by default. With `tool_execution.ptc.enabled` set to true, the default loop routes each visible tool according to `ptc_by_default`. A boolean entry in `tool_execution.ptc.tools` overrides that choice by registration identity. Removing the entry restores the declared default.

With PTC enabled, `AskUser`, `ViewImage`, `TodoList` and `SpawnAgent` default to native calls so questions, images, progress and links to child sessions remain visible. The mode controls `EnterPlanMode`, `ExitPlanMode`, `CreateGoal` and `UpdateGoal` also default to native calls. Other built-in tools, including `GetGoal`, `SendAgentMessage` and `InterruptAgent`, default to PTC. You can override any of these defaults in Tool settings.

The default loop offers a single `RunCode` entry when the filtered program directory is nonempty. `RunCode` is the PTC execution carrier controlled by `tool_execution.ptc.enabled` rather than a per-tool policy target in `permissions.tools`; each inner `call()` executes through the full unified authorization pipeline with its own tool policy and approval checks. A visible name collision blocks the request. Sending another call alongside this exclusive entry rejects the whole response before any tool starts.

A direct native call to a tool in the program directory fails with `unavailable`. The receipt shows how to call that name inside `RunCode`. The model can submit a corrected call on its next turn. Hidden and unknown names receive the same `unknown tool` diagnostic.

The sole argument, `code`, is Python running in its own Monty worker. Call tools sequentially with `call("Read", {"path": "file.txt"})`, `call("Read", path="file.txt")` or `call("GetGoal")`. Use the object form for arbitrary keys. Tool access follows the current directory, permissions and approvals. The worker has no direct access to host files, processes, network or environment.

Use deterministic iteration. The clock is frozen at the assistant message timestamp, which also seeds the program's pseudorandom generator. On recovery the host rebuilds the program using those same inputs. It reuses recorded tool results and skips sleeps in the replayed prefix. Cancellation interrupts the worker and waits for cleanup.

The TUI shows elapsed time next to `RunCode` and a code preview with the line count below it. The host measures elapsed time from the first start through completion, including waits and time spent suspended.

PTC adds no quotas to the source, steps, exchanges, return value or resources. Monty defaults apply, including its recursion, suspension and per-sleep limits. Individual tool limits and model context budgets still apply. A configured `run_budget.max_elapsed_seconds` pauses the run even during pure computation. Without it, a nonterminating computation requires cancellation. OURO sets no separate heap limit on the worker.

The original tool applies its own output limits first. A settled `completed` step yields JSON with `content`, `structured`, `is_error`, `resources` and `output_truncated`. A program can aggregate errors and return success. Host rejection, broken contracts, implementation faults, unknown effects, interrupted settlement and cancellation stop execution without a value for the step.

Return a finite JSON value directly or use a final expression. Returned tuples become JSON arrays, including nested tuples from `list(itertools.combinations(items, 2))`. Use string keys for objects and lists for arrays in `call()` arguments. If the result is `None`, printed text becomes the result when available, subject to the configured tool text limit. With no output the result is JSON `null`.

When a host operation is unavailable, the diagnostic names the operation and its line in the submitted program. For incompatible data, the diagnostic identifies the argument or return value and points to the offending field, such as `$.rows[0]` for a set that needs conversion to a list.

The exact object `{"value": data}` still delivers just `data`. Use `{"value": data, "resources": ["2/1"]}` to select the first resource from step two. The host checks delivery and ownership in the same session, run and outcome. It reuses existing resources in first-selection order. Paths, URIs and database IDs cannot select resources. The parent receipt contains the JSON value as text and any selected media.

After an exclusive step the program may consume the result and return. Any further call stops before dispatch and requires a new decision. Every subsequent parent failure or abort reports the committed step and business outcome. A bounded `Result.notice` can carry a user's choice or feedback. Existing changes remain committed.

### Program example

This `RunCode` body searches the first 30 lines of up to five files. It reports failed and incomplete reads separately so the model can identify files that still need inspection.

```python
listing = call("Glob", {"path": "docs/specs", "pattern": "*.md"})
if listing["is_error"]:
    return {"status": "listing_failed", "hits": []}

names = listing["structured"]["matches"][:5]
hits, failed, incomplete = [], [], []
for name in names:
    page = call("Read", {"path": "docs/specs/" + name, "limit": 30})
    if page["is_error"]:
        failed.append(name)
        continue
    if "approval" in page["content"].lower():
        hits.append(name)
    next_line = page["structured"]["next_offset"]
    if (page["output_truncated"] or page["structured"]["line_truncated"]
            or (next_line is not None and next_line <= 30)):
        incomplete.append(name)

return {"checked": len(names) - len(failed), "hits": hits,
        "failed": failed, "incomplete": incomplete}
```

## Permissions

Authorization separates objective tool capability (`effect`) from user policy (`allow`, `ask`, `deny`) and the session approval mode (`ask`, `review`, `full_auto`). Every tool declares one of four effects: `control` (workflow controls and interactive tools, restricted to built-ins and trusted local plugins), `read_only`, `state_changing`, or `unknown` (uses the same default approval requirement as `state_changing`, but cannot pass `builtin.rules`). The session is the sole runtime owner of `approval_mode` and `unattended` across all run origins (user input, scheduled tasks, plugin continuations, async child deliveries, and recovery); main sessions may be adjusted at any time for subsequent checks, while subagent sessions keep the values resolved at creation time.

Each policy-controlled tool has a single-tool policy and at most one owning group. Both overrides are optional.

| Tool source | Single-tool policy | Group policy |
|---|---|---|
| Built-in | `permissions.tools["ouro.host/tools/<Name>"]` | None |
| Plugin | `permissions.tools["<owner>:<tool_name>"]` | `permissions.plugins[owner]` |
| Plugin-bundled MCP | `permissions.tools["<owner>:<exposed_name>"]` | `permissions.plugins[owner]` |
| User-configured MCP | `tool_policy_overrides[remote_name]` on the server | Server `policy` |

The engine publishes `tools` and `tool_policies` through `GET /v1/capabilities`. Tool definitions identify the source as `builtin`, `builtin_plugin`, `user_plugin` or `mcp`. Each definition records the advertised effect and the trusted execution effect. Authorization and recovery use the latter. The policy directory uses the same identity and group selection as execution. It includes unavailable tools with saved overrides so users can clear them. Plugin-owned MCP tools inherit the owning plugin's policy. Independently configured MCP tools inherit the server policy.

The engine, terminal and CLI use one validated `config/config.json` document for `permissions`, `tool_execution`, `queued_inputs`, `run_budget`, `compaction` and `skills`. A null section uses its defaults. Unknown fields are rejected. Each entry in `skills.paths` is an object with a path and an optional source (`user` or `workspace`). The CLI can preconfigure a dedicated compaction route. Saving a terminal form requires an available endpoint on an enabled provider. Updates validate the full document under the file lock and preserve unrelated sections. Invalid settings prevent publication. User-configured MCP policies live in `config/mcp.json`. See [MCP names and identities](extensions.md#calls-and-diagnostics). The `RunCode` carrier and the [two reserved session readers](#reading-other-sessions) have no tool policy.

1. `deny` at any applicable level blocks the call across all approval modes, including `full_auto`, unattended execution, and `control` tools.
2. Soft overrides (`allow`, `ask`) resolve from specific to general: tool override beats owning group override, which beats the session approval mode. `allow` skips confirmation in `ask` and `review` globally (without imposing path restrictions, while still obeying workflow guards and delegation ceilings); `ask` requires confirmation in `ask` and `review` (including for `read_only` and `control` tools) unless the user has granted session consent. `full_auto` skips that confirmation.
3. With no override, `control` and `read_only` proceed automatically while `state_changing` and `unknown` require `ask` in `ask` mode, reviewer evaluation (`review`) in `review` mode, and proceed automatically in `full_auto`.

When the requirement is `review`, the configured `ApprovalReviewer` (default `builtin.rules`) returns `allow` or escalates to `ask`. A missing reviewer, timeout, error or invalid verdict also escalates. After review the host checks current policy and target binding before using the verdict. A reviewer cannot override a denial or a requirement for human confirmation.

`builtin.rules` requires `state_changing` and a trusted, complete `FileScope` for exclusive creation or append inside the workspace. The host expands `~` and resolves links once per authorization check, allowing missing files. Guards and reviewers receive the original paths, resolved base directory and resolved targets. Built-in `Write` and `Edit` use the verified targets at dispatch. A session may omit its workspace, but a supplied workspace must be nonblank. Without a workspace, the rules require confirmation even when a process working directory is available.

The reviewer escalates path errors, link loops and targets outside the workspace. It checks both the supplied path and the resolved target for sensitive components, ignoring case. These include `.git`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.env`, `.env.*`, `.envrc`, `.npmrc`, `.pypirc`, `.netrc`, `*.pem` and `*.key`. Overwrites, edits, deletions, unknown effects and missing scope also escalate. This check does not sandbox the filesystem or guarantee that appended data is harmless.

Reviewers with `needs_context=true` receive bounded arguments, attributed inputs and recent execution steps. The 32 KiB current-call budget includes the header, file scope, arguments and metadata. Larger calls escalate without invoking the reviewer. The host caches history and sibling sizes for the batch.

`before_tool_call` hooks execute in two explicit phases: `phase="transform"` (argument rewriting into host-owned JSON copies, followed by schema validation) runs before `phase="guard"` (read-only constraints that see final validated arguments and any trusted `file_scope`). An approval or reviewer grant binds the matching call, attempt, tool binding, file scope (including its absence), active session workspace, resolved base directory (covering both unset and relative workspaces), and approved arguments across waits and resumes. Missing target evidence cannot reuse a prior grant. If a transform hook changes arguments after user approval, the prior grant is revoked and fresh human confirmation is required even if the session mode has since relaxed. Explicit user argument edits during approval recompute and rebind the target scope. The host rechecks after hooks, reviews, slot waits and approval resumes. Changes to the workspace, base directory, binding, declared scope or resolved targets invalidate the authorization. An unresolved target cannot be dispatched. Once execution starts, arguments are locked. A pending user answer survives an intervening approval wait. In unattended mode the host declines new requests for human approval with a bounded diagnostic. Existing waits stay pending.

## Batches and waiting

The engine checks the complete submission for exclusive calls before dispatch. A mixed submission containing an `exclusive` tool fails without a start, a business callback or a tool count. The Plan and Goal mode-changing tools retain this constraint.

| Batch behavior | Scheduling in parallel mode |
|---|---|
| `serial` (default) | One call per batch. This includes Write, Edit, Bash, AskUser, SpawnAgent and undeclared plugin or MCP tools. |
| `parallel` | Group adjacent opt-in calls up to `max_concurrency`. Read, Glob and Grep opt in. |
| `exclusive` | The submission must contain exactly this call. |

Sequential mode and a parallel limit of one both isolate every call. Each batch settles before the next begins. A wait for approval, input or a synchronous child blocks later batches even when execution slots are available. Calls in the active parallel batch can finish independently. Results are published in submission order. A change to the declaration of a finished sibling leaves the pending call's original admission intact. Resumption checks the pending call against its frozen group. A shared group still requires parallel eligibility and a multi-call submission cannot resume a tool that now requires exclusive use.

| Call state | Meaning |
|---|---|
| `ready` | Admitted but not started |
| `running` | Start recorded, outcome pending |
| `waiting_approval` | Requires a decision on this call |
| `waiting_user` | Requires an answer, such as an AskUser response |
| `waiting_child` | Awaits a delegated result |
| `completed` | The handler returned a valid observation, including a business error |
| `failed` | The host rejected the operation or could rule out an external change after a failure |
| `aborted`, `unknown_outcome` | Stopped or unable to verify the effect |

Each pending question or approval receives a host-generated `wait_id`. A client echoes the observed ID. The engine checks the session, run, history epoch, batch, call, attempt, wait type and ID under the execution lock. An old answer cannot resolve a later question on the same attempt. Legacy waits without an ID accept the original identity. A synchronous delegation waits for its own delegation ID.

The approval answer has a boolean `approved`. A false answer may include a `reason` for the agent. It produces an `approval_declined` receipt for this call alone. A primary session can include `for_session: true` with an affirmative decision on the unchanged request. The host derives the grant from the pending binding and checked workspace. It commits the grant with dispatch or answer delivery, after live checks. A stale answer, rejected call or post-approval rewrite cannot create a grant.

A matching grant satisfies policy `ask` and `review` across modes. Tool and group denials, guard decisions and fresh approval after a rewrite retain precedence. Parallel siblings already waiting on the same tool for policy approval re-enter the full checks with their own bound arguments and targets. A session grant never counts as a per-call user decision on those siblings.

The host records what to do after the wait separately from the reason for waiting. Approval can release an initial execution, delivery of an ordinary answer or continuation of a resumable tool. It preserves any pending answer. A hook that changes approved arguments invalidates the approval. Once started, arguments are fixed. Every continuation checks the bound target and current authority.

## Outcomes and accounting

A valid business error has status `completed` and an observation with `is_error=true`. Examples include an Edit with no match, a known target access error, a nonzero shell exit, a confirmed command timeout, requested plan revisions and a valid MCP error result. Write failures with uncertain partial effects require verification.

A rejected approval, invalid final arguments, an unavailable binding or a confirmed unsent request produces a host diagnostic. After handler entry, an unexpected exception or broken result contract produces `failed` for a trusted read-only tool and `unknown_outcome` when an external change is possible. In the latter case later batches receive skipped receipts. The host stores a bounded diagnostic and reason code separately from the tool's data. A synthetic receipt creates no tool observation.

Only valid tool returns reach `after_tool_call`, including business errors. The run and Goal count each dispatched attempt once on settlement or abandonment. For `RunCode`, only the tools dispatched by the program count. A wait, a rejected operation before start and an unscheduled suffix add no starts. Repeating a failed operation requires a new decision and call ID.

## Reading other sessions

`ListSessions` and `ReadSession` are static read-only built-ins. Their identities are exempt from permission overrides, confirmation and approval review in every mode, including unattended runs and calls inside `RunCode`. They follow the usual tool routing rules. Opening a side conversation leaves the main tool catalog unchanged.

- `ListSessions` defaults to `scope="related"`. Use `workspace` or `all` for wider discovery in the same home. Both wider scopes include delegated sessions with `relationship="subagent"`. The related group contains only the main conversation and its sides. The result excludes the caller and reports ID, title, relationship, status, committed sequence and archive state. Filter by title or ID substring with `query`. Page with `offset` and `next_offset`.
- `ReadSession` requires another session's `session_id`. It defaults to unread committed exchanges. `detail="brief"` includes user prompts, public replies and tool status lines. `full` adds tool arguments and result text. Both omit private reasoning, harness records, incomplete streams and unfinished tool exchanges. Only side conversations hide the prefix inherited from their main conversation. An independent fork owns its copied history. Use `start_seq=1` to read it from the beginning even after removal of the source.
- Supply inclusive `start_seq` or `end_seq` to revisit a range. Pages preserve whole exchange boundaries. Resume with `start_seq` set to `next_seq`. Rendered text is limited to 16,000 characters per page. An oversized single exchange carries `truncated=true`. Both tools default to a `limit` of 20 and accept 1 through 100.
- Only a contiguous read advances delivery. A jump across unread exchanges leaves the gap available. A changed target anchor sets `history_revised` and lets incremental reading continue from surviving evidence.

## Arguments and built-in tools

The argument model generates the published JSON schema. Integer fields accept exact integral numbers, including `1.0`, and reject booleans, numeric strings, and lossy conversions. Boolean fields accept only booleans. Omitted fields use defaults. Null requires a nullable declaration. Built-in file, search, list, and shell tools reject unknown fields.

- Read returns numbered UTF-8 text, using a one-based offset. Each page contains at most 1,000 lines or 100,000 UTF-8 bytes. A truncated result reports the next offset.
- Write creates (`mode="create"`, using atomic exclusive creation so an existing file cannot be truncated), overwrites (`mode="overwrite"`, default), or appends (`mode="append"`) UTF-8 content and creates missing parent directories. Edit replaces the first literal match by default or all matches when requested.
- TodoList takes the full list each time. An empty array clears the displayed list. Null is invalid. Each result belongs to that call.
- `AskUser` declares `effect="control"` and waits for a reply in interactive sessions, including those with `full_auto` tool approval. In [unattended mode](automation.md#unattended-execution) it returns `is_error=false` with guidance in `result.content` to decide independently. The result omits `structured.answer`.
- `SpawnAgent` lists the enabled profiles allowed by the spawn policy. If none qualify, OURO omits it from the catalog. `SendAgentMessage` and `InterruptAgent` remain available for [existing child sessions](automation.md#delegation-to-child-agents). Side conversations expose none of these delegation controls.
- The command tool uses the detected shell. On Windows the order is PowerShell 7, Windows PowerShell, then Command Prompt. On POSIX it is Bash, then sh. No supported shell means no command tool.

Relative paths resolve against the session workspace or the process directory when unset. Absolute paths and links follow host filesystem rules. The workspace does not sandbox tools.

## File search

Glob and Grep prefer ripgrep when available at startup. The selected implementation determines the advertised arguments. A runtime failure returns an error without switching backends.

Glob enumerates candidates, counts all matches, and retains the newest requested entries in a bounded heap. Relative path breaks modification-time ties. Native enumeration uses NUL-separated filenames. A partial or timed-out scan cannot report a complete count.

Grep supports file lists, content with line context, and counts. Native search reports ripgrep order and treats exit code 1 as no matches. Native regular expressions do not support lookaround or backreferences. The Python implementation supports paged results and counts matching lines. Its directory scan uses ignore rules from `.rgignore`, `.ignore`, and `.gitignore` in that order.

`exclude_dirs` accepts literal directory names at any depth or relative paths from the search root. It rejects absolute paths and parent traversal. Explicit file arguments bypass directory exclusion. Search skips sensitive files and avoids following links during traversal.

## Images and output limits

ViewImage accepts a local `path` and optional `detail`. The default `high` fits the image inside 2048 by 2048 pixels without enlarging it. `original` preserves resolution. Both apply EXIF orientation. The decoder checks content, regular-file status, a 32 MiB source limit, and a 40-million-pixel frame limit. Animated or multipage files contribute only their first frame.

Validated PNG, JPEG, and WebP can retain their original bytes. Resized, reoriented, GIF, BMP, and TIFF inputs produce static PNG. Invalid files, SVG, and PDF fail. The result contains text, typed image content, and metadata. The terminal displays the path and dimensions.

Result text shares `max_output_chars` across blocks. Media shares a separate `max_output_media_chars` limit, defaulting to 20 Mi characters. An over-limit media block is replaced with an explanation. Model context limits apply separately.

## Cancellation and processes

Shell commands run in a separate process group with a positive finite timeout, defaulting to 30 seconds. Standard output and error drain concurrently. They share a retention budget and report truncation separately. Timeout or abort initiates process-tree cleanup. Pipe shutdown has a bounded wait.

Recovery preserves confirmed outcomes and valid waits. It aborts unstarted rows of the interrupted batch and classifies unresolved starts using the effect evidence recorded at dispatch. A later group without rows remains eligible for normal execution unless an uncertain result or interrupted settlement ended the submission.

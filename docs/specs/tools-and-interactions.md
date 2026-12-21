# Tools, permissions, and interaction

A tool definition describes its name, arguments, effect, permission mode, and batch behavior. Each call has a `batch_id`, a `tool_call_id`, an `attempt`, and an ordering key `seq`. The engine records the start separately from the outcome so recovery can identify uncertain external effects.

## Programmatic tool calling

Programmatic tool calling (PTC) is disabled by default. With `tool_execution.ptc.enabled` set to true, the default loop routes each visible tool according to `ptc_by_default`. A boolean entry in `tool_execution.ptc.tools` overrides that choice by registration identity. Removing the entry restores the declared default.

With PTC enabled, `AskUser`, `ViewImage`, `TodoList` and `SpawnAgent` default to native calls so questions, images, progress and links to child sessions remain visible. The mode controls `EnterPlanMode`, `ExitPlanMode`, `CreateGoal` and `UpdateGoal` also default to native calls. Other built-in tools, including `GetGoal`, `SendAgentMessage` and `InterruptAgent`, default to PTC. You can override any of these defaults in Tool settings.

The default loop offers a single `RunCode` entry when the filtered program directory is nonempty. A visible name collision blocks the request. Sending another call alongside this exclusive entry rejects the whole response before any tool starts.

A direct native call to a tool in the program directory fails with `unavailable`. The receipt shows how to call that name inside `RunCode`. The model can submit a corrected call on its next turn. Hidden and unknown names receive the same `unknown tool` diagnostic.

The sole argument, `code`, is Python running in its own Monty worker. Call tools sequentially with `call("Read", {"path": "file.txt"})`, `call("Read", path="file.txt")` or `call("GetGoal")`. Use the object form for arbitrary keys. Tool access follows the current directory, permissions and approvals. The worker has no direct access to host files, processes, network or environment.

Use deterministic iteration. The clock is frozen at the assistant message timestamp, which also seeds the program's pseudorandom generator. On recovery the host rebuilds the program using those same inputs. It reuses recorded tool results and skips sleeps in the replayed prefix. Cancellation interrupts the worker and waits for cleanup.

The TUI shows elapsed time next to `RunCode` and a code preview with the line count below it. The host measures elapsed time from the first start through completion, including waits and time spent suspended.

PTC adds no quotas to the source, steps, exchanges, return value or resources. Monty defaults apply, including its recursion, suspension and per-sleep limits. Individual tool limits and model context budgets still apply. A configured `run_budget.max_elapsed_seconds` pauses the run even during pure computation. Without it, a nonterminating computation requires cancellation. OURO sets no separate heap limit on the worker.

The original tool applies its own output limits first. A settled `completed` step yields JSON with `content`, `structured`, `is_error`, `resources` and `output_truncated`. A program can aggregate errors and return success. Host rejection, broken contracts, implementation faults, unknown effects, interrupted settlement and cancellation stop execution without a value for the step.

Return a finite JSON value directly or use a final expression. Returned tuples become JSON arrays, including nested tuples from `list(itertools.combinations(items, 2))`. Use string keys for objects and lists for arrays in `call()` arguments. If the result is `None`, printed text becomes the result when available, subject to the configured tool text limit. With no output the result is JSON `null`.

When a host operation is unavailable, the diagnostic names the operation and its line in the submitted program. For incompatible data, the diagnostic identifies the argument or return value and points to the offending field, such as `$.rows[0]` for a set that needs conversion to a list.

The exact object `{"value": data}` still delivers just `data`. Use `{"value": data, "resources": ["2/1"]}` to select the first resource from step two. The host checks delivery and ownership in the same session, run and outcome. It reuses existing resources in first-selection order. Paths, URIs and database IDs cannot select resources. The parent receipt contains the JSON value as text and any selected media.

After an exclusive step the program may consume the result and return. Any further call stops before dispatch and requires a new decision. Every subsequent parent failure or abort reports the committed step and business outcome. A bounded decision summary can carry a user's choice or feedback. Existing changes remain committed.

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

The effective decision is `auto`, `approval`, or `deny`. With `permission_control=tool`, the definition controls the decision. For host-controlled tools, an explicit tool setting overrides the default. A configured denial blocks the call. Otherwise the session selects a mode or uses `inherit` to keep the configured decision. Additional constraints can only narrow access.

An approval applies to the matching call, attempt and approved arguments. If a hook changes those arguments after approval, the final arguments must pass validation and receive fresh approval. Once execution starts the arguments are locked. A pending user answer survives an intervening approval wait. Unattended operation can resolve eligible approvals automatically. It cannot bypass a denial or supply a fabricated human answer.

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

The host records what to do after the wait separately from the reason for waiting. Approval can release an initial execution, delivery of an ordinary answer or continuation of a resumable tool. It preserves any pending answer. A hook that changes approved arguments invalidates the approval. Once started, arguments are fixed. Every continuation checks the bound target and current authority.

## Outcomes and accounting

A valid business error has status `completed` and an observation with `is_error=true`. Examples include an Edit with no match, a known target access error, a nonzero shell exit, a confirmed command timeout, requested plan revisions and a valid MCP error result. Write failures with uncertain partial effects require verification.

A rejected approval, invalid final arguments, an unavailable binding or a confirmed unsent request produces a host diagnostic. After handler entry, an unexpected exception or broken result contract produces `failed` for a trusted read-only tool and `unknown_outcome` when an external change is possible. In the latter case later batches receive skipped receipts. The host stores a bounded diagnostic and reason code separately from the tool's data. A synthetic receipt creates no tool observation.

Only valid tool returns reach `after_tool_call`, including business errors. The run and Goal count each dispatched attempt once on settlement or abandonment. For `RunCode`, only the tools dispatched by the program count. A wait, a rejected operation before start and an unscheduled suffix add no starts. Repeating a failed operation requires a new decision and call ID.

## Arguments and built-in tools

The argument model generates the published JSON schema. Integer fields accept exact integral numbers, including `1.0`, and reject booleans, numeric strings, and lossy conversions. Boolean fields accept only booleans. Omitted fields use defaults. Null requires a nullable declaration. Built-in file, search, list, and shell tools reject unknown fields.

- Read returns numbered UTF-8 text, using a one-based offset. Each page contains at most 1,000 lines or 100,000 UTF-8 bytes. A truncated result reports the next offset.
- Write overwrites or appends UTF-8 content and creates missing parent directories. Edit replaces the first literal match by default or all matches when requested.
- TodoList takes the full list each time. An empty array clears the displayed list. Null is invalid. Each result belongs to that call.
- `AskUser` waits for a reply in interactive sessions, including those with automatic tool approval. In [AFK mode](automation.md#unattended-execution) it returns `is_error=false` with guidance in `result.content` to decide independently. The result omits `structured.answer`.
- `SpawnAgent` lists the enabled profiles allowed by the spawn policy. If none qualify, OURO omits it from the catalog. `SendAgentMessage` and `InterruptAgent` remain available for [existing child sessions](automation.md#delegation-to-child-agents).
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

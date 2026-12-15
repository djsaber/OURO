# Sessions and runs

The engine owns execution. A window can submit input, disconnect after acceptance, and reconnect to the same home to see the result. A session outlives any individual run.

## Identity

- `session_id` identifies a conversation. Its metadata holds the workspace, model route, and reasoning preferences. Its state tracks `idle`, `running`, `suspended`, or `failed`, the active run, and the history epoch.
- `input_id` links admission, queuing, withdrawal, and consumption. A receipt identifies the consuming run. Several inputs can share one run.
- `run_id` identifies execution in a particular history epoch. A run records its origin, driver, budget, checkpoint, and outcome.
- `message_id` identifies a message. Within a session, `seq` orders messages. Input, turn, and run IDs establish provenance.

## Execution

1. `create_with_input` commits a session and its first input together. `enqueue` admits input to an existing session. Admission checks attachments. Merged input retains its queue position.
2. The scheduler wakes the session. Under its execution lock, the engine checks the active run, history epoch, and queue state.
3. `start_run` commits the claimed input identities, messages, and run together. A `follow_up` waits for a later run. A `steer` input can join the active driver before its next model request and cannot select a different driver.
4. The turn pipeline prepares context, streams the model response, settles usage, and dispatches tools. The active attempt holds unfinished text in memory.

## Run transitions

| State | Ordinary successors | Meaning |
|---|---|---|
| `queued` | `running`, `terminated` | Waiting for dispatch |
| `running` | `suspended`, `completed`, `terminated` | Driver executing |
| `suspended` | `running`, `terminated` | Requires `suspend_reason` of `approval`, `user_input`, or `child_wait` |
| `completed` | None | Finished normally |
| `terminated` | None | Requires `termination_reason` of `aborted`, `failed`, or `paused` |

Each reason field is valid only in its corresponding state. The CLI projects a suspension as `waiting_approval`, `waiting_user`, or `waiting_child` and a termination as its reason.

## Limits and recovery

A driver receives a `RunDriverContext` and optional `DriverResume`. It can request a model turn, execute a tool batch, suspend, or finish. A positive budget can limit rounds, input tokens, output tokens, or elapsed seconds. The engine checks the next round and cumulative token consumption before each model request. Each tool group checks cancellation, elapsed time and delegation limits before entering or resuming. The final allowed model round can still execute the tools it requested.

A waiting call keeps its batch and attempt identity. Recovery reuses settled results and flags uncertain external effects instead of repeating them. Explicit abort requests cancellation and waits for settlement. A failed or paused agent run can resume from a valid checkpoint after the engine checks the active work and history epoch. A completed run stays closed.

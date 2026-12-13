# Delegation to child agents

A main session can delegate a bounded task to a child session. `SpawnAgent` creates the delegation, `SendAgentMessage` sends instructions, and `InterruptAgent` requests cancellation. A child cannot create another child.

## Admission

An `AgentProfile` defines an ID, instructions, tools, and optional model and budget. `SpawnPolicy` controls agent selection, permitted routes, execution modes, writes, and MCP access. Settings use revisions to prevent concurrent changes from silently replacing one another.

`SpawnAgent` requires `agent_id` and a nonempty `task`. It accepts a description, an execution mode, and up to 16 distinct resource references. An unavailable definition, model, or explicitly requested tool causes admission to fail.

## Identity and authority

A `DelegationRecord` links the root, parent, parent run, and child. A tool request also binds its batch and call. Reusing an idempotency key within a root requires the same request identity. A delegation progresses from `requested` to `running` and then to `completed`, `failed`, or `cancelled`. Closing the delegation is recorded separately.

`DelegatedAuthority` binds workspace, model, approval and interaction settings, and permitted tools. A tool must match by name, identity, effect, and source. Current policy may narrow those permissions. The receiving session owns independent copies of shared files.

## Delivery and recovery

In `sync` mode the parent can suspend with `child_wait`. Completion resumes the matching call. In `async` mode the parent can continue immediately. The result returns as input with a stable identity.

Use `delegation_id` to address the child. A follow-up queues work and a steering input can join the next eligible request. A root window may display a child's pending interaction, but the answer must match the child's call.

Each session executes serially. The root budget includes descendant consumption. Recovery uses committed delegation, run, and delivery records to complete outstanding work. Interrupting a child leaves external effects intact.

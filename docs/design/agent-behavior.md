# Agent behavior and user control

“Why do names disappear from the export?” and “Fix the export so every name survives” can start with the same investigation. They give the agent different reasons to stop. OURO asks the agent to judge progress against the user's intended outcome and leaves consequential choices with the person who owns them.

## Match initiative to the request

A small example that reproduces the loss and explains its cause may answer the first question. Changing the file format could disrupt other users. For the second request, stopping at a diagnosis leaves the repair undone. The same tools may be available in both cases.

The agent can investigate whether the writer or reader loses the names and choose a suitable check. Reading back a previously failing name gives stronger evidence than a successful file write. A separate review on every request would add time and cost even to a simple explanation. OURO asks the agent to check its work as it goes and disclose what it could not verify.

## Ask for the decision that is missing

Suppose the repair could preserve compatibility with an old reader or support longer names, but only one of those outcomes is possible. Permission to edit the exporter tells the agent little about which outcome the user values more.

OURO keeps questions about intent separate from approval of a proposed action. A user can approve routine operations automatically and still decide which readers the project needs to support. That choice can change the entire approach.

When the user chooses unattended work, OURO tells the agent that the user is away if it asks a general question. The agent can use existing evidence, finish independent checks and explain any unresolved choice. Some decisions have an explicit unattended policy, while new requests for tool execution approval are automatically declined so unattended mode never widens permissions (see [tool approval and unattended control](tool-approval.md)). Switching modes leaves earlier questions and approvals pending so a change of preference cannot answer a question the user has yet to see.

## Make room for a plan

When the user wants to weigh the alternatives first, Plan lets the agent examine the project and refine a proposal. OURO restricts tool edits to the plan document during that discussion. This protects the project from premature changes at the cost of leaving some feasibility questions open.

A user might accept a plan that preserves the old format and object to a revision that replaces it. A changed proposal needs a fresh review. Feedback keeps planning open. When planning ends, OURO distinguishes a user's acceptance from a decision made under unattended policy. The original scope and tool permissions still govern the work that follows.

## Give continued effort a stopping point

A user may instead want the agent to keep working until all supported readers preserve every name. An active Goal lets OURO continue beyond a progress report. The agent explains the evidence for completion or identifies the obstacle and what would allow progress. OURO can require an account of the evidence. Its quality still depends on the agent's judgment.

Waiting for plan review and automatically pursuing an objective would pull the session in opposite directions. OURO keeps those modes mutually exclusive while active. Even with a goal, repeated replies can consume resources without checking another reader. OURO can pause an unproductive cycle or stop at the user's budget with the unfinished objective still visible.

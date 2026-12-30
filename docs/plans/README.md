# Product directions

These topics are open design questions. They have no assigned release or delivery date.

## Desktop client

A desktop window could share the local execution engine with terminal clients. The open questions are how to restore the workspace, preview files, and resolve an approval when another window acts first.

## Long-term memory

A useful memory system would identify the source of each entry and let the user inspect, edit, or revoke it. Retrieval would also need a defined share of the model's context budget.

## Tasks with dependencies

Linked tasks need a way to represent prerequisites, retry failed steps, and report progress across runs without repeating completed external work.

## Historical decisions

The [side conversations and cross-session context refactoring plan](2026-12-29-side-conversations-refactoring-plan.md) records the implemented session topology, exchange rules and acceptance criteria.

The [tool approval refactoring plan](2026-12-24-approval-architecture-refactoring-plan.md) records the 2026-12-24 review, implemented decisions and acceptance criteria.

The [review archive](archive/README.md) records the core, terminal and SQLite storage redesigns and their original evaluation criteria.

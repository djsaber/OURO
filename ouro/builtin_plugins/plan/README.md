# Plan

The built-in owner `plan` registers `plan:plan`, `EnterPlanMode` and `ExitPlanMode`. Its `primary_behavior` mode is exclusive with Goal.

Use `/plan on` to enter planning, send the request as a separate message, and inspect the active path with `/plan status`. The plugin allocates a Markdown path under its private session directory. While active, the tool hook allows read-only operations and restricts writing to the designated plan file via the supported writers. This policy applies to OURO tool calls. Operating-system permissions still govern the process.

`ExitPlanMode` presents the plan for review. A changed file invalidates the pending review. Acceptance releases the mode. Other responses return feedback while keeping the plan active. Use `/plan off` to leave the mode explicitly.

In AFK mode, `ExitPlanMode` checks the plan again and records the host policy decision before leaving Plan mode. It selects a single proposed option automatically and leaves a choice among multiple options to the agent. This review is independent of `AskUser`.

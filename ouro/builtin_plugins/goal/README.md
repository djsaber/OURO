# Goal

The built-in owner `goal` registers the session command `goal:goal`, the tools `GetGoal`, `CreateGoal` and `UpdateGoal`, and a mode in the `primary_behavior` domain. Plan uses the same domain.

Use `/goal <objective>` to start and `/goal status` to inspect the current objective. Use `/goal pause` and `/goal resume` to control automatic progress. Check the stop report before resuming. A token budget applies to total recorded usage.

Use `/goal replace <objective>` to change the objective while retaining the accumulated usage. Use `/goal cancel` to release the mode.

# Tool execution

OURO lets a model delegate routine work while keeping the user in control of consequential decisions. The choice of how to call a tool depends on who needs its result and how much judgment the next step requires.

## Choose where decisions happen

Consider two requests about the same set of documents. Finding every document that mentions approval takes a predictable sequence of reads and comparisons. Deciding whether the approval rules contradict one another requires judgment.

With native calls, the model can read the relevant passages and judge whether the rules conflict. With programmatic tool calling (PTC), it can delegate the search to a short program and ask for just the matching passages. An application that already manages the workflow can direct the same tools through a custom driver.

PTC can save model turns and keep lengthy intermediate results out of the conversation. For a single read, writing and running a program adds work with little benefit. OURO keeps native calls available and lets users choose which tools a program can use.

## Keep authority with the user

All callers follow the same rules for access, approval and cancellation. A program can combine available tools, but it gains no additional authority. The user can review the actual change once its target and scope are known.

Some decisions change the basis for everything that follows. If a user chooses one of two plans, work prepared before that choice may no longer be appropriate. OURO ends the sequence at that decision and preserves the choice even if the program fails while reporting it.

## Keep the conversation focused and the work traceable

The conversation should contain the evidence needed for the next decision. The execution history should let the user account for the work performed. Keeping these purposes separate lets a program return a short list of matches while OURO retains the individual reads for review.

A useful summary also makes gaps visible. If two documents were unreadable, the model needs to know which ones before it can conclude that the search was complete.

## Resume without repeating actions

A user may return to an approval request after restarting OURO. The system keeps the results of completed actions so it can repeat a calculation without repeating a file edit or sending a second message.

If an interruption leaves the outcome of a write uncertain, an automatic retry could duplicate the change. OURO stops and reports what needs verification. Cancelling the remaining work also leaves completed changes in place.

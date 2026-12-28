# Tool execution

A tool gives the agent a specific action it can request, such as reading a document or filing a report. OURO lets the model delegate routine work while keeping the user in control of what happens and preserving evidence of the result.

## Choose where decisions happen

Consider two requests about the same set of documents. Finding every document that mentions approval takes a predictable sequence of reads and comparisons. Deciding whether the approval rules contradict one another requires judgment.

With native calls, the model can read the relevant passages and judge whether the rules conflict. With programmatic tool calling (PTC), it can delegate the search to a short program and ask for just the matching passages. An application that already manages the workflow can direct the same tools through a custom driver.

PTC can save model turns and keep lengthy intermediate results out of the conversation. For a single read, writing and running a program adds work with little benefit. Users can choose which tools the model calls directly and which it calls through a program.

If the model calls a program-only tool directly, OURO rejects the call and explains how to try again. Even after a pause, OURO limits that guidance to tools it offered on the original turn so guessing a name cannot reveal a hidden tool.

## Keep authority with the user

All callers follow the same rules for access, approval and cancellation. A program can combine available tools, but it gains no additional authority. The user can review the actual change once its target and scope are known.

A Model Context Protocol (MCP) server can offer a search across an external document collection. The service has its own access to those documents. Describing a search as read-only helps the model choose a tool, but the service's description alone cannot grant permission unless the user explicitly opts in to trusting that server's annotations. OURO relies on local policy and explicit trust to decide whether the call may proceed (see [tool approval and unattended control](tool-approval.md)).

Approval belongs to the proposal the user saw. A late reply from another window cannot authorize a similar action that has since taken its place. If the destination of a report changes after review, the earlier approval no longer covers it.

Some decisions change the basis for everything that follows. If a user chooses one of two plans, work prepared before that choice may no longer be appropriate. OURO ends the sequence at that decision and preserves the choice even if the program fails while reporting it.

## Keep the conversation focused and the work traceable

The conversation should contain the evidence needed for the next decision. The execution history should let the user account for the work performed. Keeping these purposes separate lets a program return a short list of matches while OURO retains the individual reads for review.

A useful summary also makes gaps visible. If two documents were unreadable, the model needs to know which ones before it can conclude that the search was complete. The agent might obtain both documents elsewhere and finish successfully. The earlier errors still help a user understand how it reached its conclusion.

## Resume without repeating actions

A user may return to an approval request after restarting OURO. The system keeps the results of completed actions so it can repeat a calculation without repeating a file edit or sending a second message.

Suppose the agent goes on to submit the findings to a reporting service. “I'll submit it now” expresses intent. A record that the submission began tells the user more, but only a reply from the service or an independent check can establish that the report arrived.

A rejection gives the agent evidence it can act on. Losing the connection before a reply leaves open the possibility that submission succeeded. OURO records the start separately from the outcome and stops to flag uncertainty when trying again could create a duplicate. Cancelling the remaining work also leaves completed changes in place.

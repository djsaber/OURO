# Model context

At the end of a long investigation, a user asks whether a repair meets a requirement from the first message. The latest test results matter, and so does the original wording. OURO keeps the conversation available for review while deciding how much of it the model can use in each request.

## Spend limited space on the next decision

The model has room for only so much material at once. Project guidance, descriptions of available actions and earlier exchanges all compete for that space. A request may also need to leave room for the answer. Sending every early log again can crowd out the current investigation. Dropping the oldest messages first risks losing the requirement that gives the tests meaning.

OURO uses compaction to summarize earlier work and retain recent exchanges in detail where possible. This lets the agent continue without requiring the user to start a new conversation and reconstruct the problem from memory.

## Keep evidence with the question it answers

Suppose the agent asked for two checks. One passed and the other could not start. Retaining only the pass could make an incomplete investigation look conclusive. OURO keeps a group of tool requests and their replies together. The user's attachments and explicit references to related conversations also belong with the instructions they qualify, recorded as distinct context entries rather than rewriting the user's own wording.

Preserving those relationships can leave some space unused. If even the shortened request cannot fit, stopping gives the user a chance to narrow the task. Quietly dropping part of an exchange would make it hard to tell what the agent still knows.

## Preserve decisions and uncertainty in a summary

A useful summary explains the user's objective, the evidence for changes already made, which attempts failed and what remains to verify. If the agent tried to publish a fix and lost the reply, the distinction between “attempted” and “confirmed” could determine whether it repeats the action.

Summarizing can itself cost model time and money. It also introduces judgment about which details matter. The original messages remain available when the exact wording of a requirement becomes important again.

## Let the user inspect the model's view

A chart can remain attached to a session even when a particular model receives only a description. A constraint visible near the top of the transcript may reach the model through a summary, and context pulled from a related conversation may arrive as a bounded preview. The transcript alone cannot tell the user what informed the latest answer.

OURO lets the user inspect the prepared context and the active summary. If the answer overlooks the constraint, that evidence helps the user decide whether to supply the missing passage or challenge the agent's interpretation.

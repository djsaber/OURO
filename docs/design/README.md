# OURO design

OURO gives an agent room to pursue a user's goal while keeping the user in control of the work. The user sets the scope, the model proposes actions and the local engine applies the rules for carrying them out. The session keeps a record that the user can inspect even after the window closes or the model changes.

These documents explain the needs, constraints and trade-offs behind those choices. Start with [Design philosophy](philosophy.md) for the principles that guide OURO as a whole, and use these pages to evaluate a proposed change against the problem each decision solves.

## Design decisions

| Area | Design question |
|---|---|
| [Design philosophy](philosophy.md) | What enduring principles guide OURO as models evolve, and what should the harness refuse to own? |
| [Local-first sessions](local-first.md) | What belongs to the user's machine, the project and each open window? |
| [Conversation history and files](conversation-history.md) | Which records and files should stay together when a user edits, branches, moves or removes a conversation? |
| [Side conversations and cross-session context](side-conversations.md) | How can a user explore or collaborate alongside an active conversation without polluting its context or constraining the agent? |
| [Agent behavior and user control](agent-behavior.md) | When should an agent ask, wait for plan review or keep pursuing a goal? |
| [Instructions and skills](instructions-and-skills.md) | Which guidance belongs in every request, and which procedures should the agent consult on demand? |
| [Model context](model-context.md) | What should the model see when the full conversation no longer fits? |
| [Models and accounts](models-and-accounts.md) | Where will the next request go, under whose account and with what capabilities? |
| [Usage and budgets](usage-and-budgets.md) | Why should correcting a cost report leave the agent's allowance unchanged? |
| [Tool execution](tool-execution.md) | Who may authorize an action, and how can OURO establish what happened? |
| [Tool approval and unattended control](tool-approval.md) | How does OURO balance safety and autonomy across dynamic tools without hardcoding tool-specific rules? |
| [Plugin system](plugin-system.md) | How can a plugin shape session behavior, and what happens when the user updates or disables it? |
| [Scheduled tasks](scheduled-tasks.md) | What should happen when the schedule changes or the machine misses a due time? |
| [Delegation to child agents](agent-delegation.md) | How can a child investigate independently while the parent stays accountable for the result? |

## Writing a design document

Organize each page around a decision the user needs to understand. Keep choices together when they depend on the same rule. For example, whether a file belongs to a project or a session determines what happens to it when the user branches or transfers the conversation.

Separate decisions that can change independently, even when they appear in the same workflow. A schedule determines when a report is due. Delegation determines who investigates a question for that report and what authority they have. Either choice makes sense on its own.

Open with the user's goal and the central design choice. Use short, action-oriented headings to explain the alternatives, what could go wrong and why the chosen approach is worth its cost. Close with a consequence or limit that matters to the user.

Keep the reasoning independent of module names, interface signatures and current limits. A reader should be able to judge a different implementation against the same goals.

## Maintenance

Revisit a page when the user need, constraints or trade-offs change. Use a short, lowercase filename with hyphens between words, a sentence-case title and a question in the index above.

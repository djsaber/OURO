# OURO design

Design documents explain why OURO works the way it does. Use them to evaluate a proposed change against the user needs, constraints and trade-offs behind an existing decision.

## Design decisions

- [Tool execution](tool-execution.md) explains when a model can delegate routine work, which decisions require user control and why interrupted actions need special care.

## Writing a design document

Start with a concrete situation where the choice matters. Describe what the user wants to accomplish and what could go wrong. Explain the alternatives, the reason for the chosen approach and the cost it introduces.

Use a second example when it helps show where the choice stops being useful. For instance, a program can filter many files locally, while a single read rarely justifies the extra work.

Keep the reasoning independent of module names, interface signatures and current limits. A reader should be able to judge a different implementation against the same goals.

## Maintenance

Use a short, lowercase topic name with hyphens between words. Give the page a sentence-case title and list it above. Keep each decision understandable on its own. Revisit it when the user need, constraints or trade-offs change.

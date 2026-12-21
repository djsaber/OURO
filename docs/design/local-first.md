# Local-first sessions

A user starts a review from a command, opens the conversation in a terminal and closes the window before the review finishes. Later, in a different project, they want to check the result. OURO gives the work a home on the user's machine and a lifetime independent of any window.

## Keep the project and the home distinct

Storing everything alongside the project would make a review easy to find from that checkout. It would also scatter account choices and history across directories that users routinely replace. An OURO home holds settings, sessions and usage records. Users can share them across projects or maintain separate homes for work they want to keep apart.

Each session remembers its workspace, the directory that gives relative paths their meaning. A request to check “the README” still refers to the original project when the user returns from elsewhere. The workspace alone offers no isolation. Tools can reach other files and services within their permissions.

## Give accepted work a single owner

If each window ran the review independently, opening a second window could repeat the work. Closing the first could abandon it. One local engine coordinates active work for the home. It takes responsibility for accepted input and lets one run at a time advance each conversation.

An ordinary follow-up can wait its turn. A correction such as “the figures are in euros” may need to reach the next model decision. OURO lets the user steer work in progress without disturbing a request already sent. Closing the last window can leave work consuming resources, so stopping it takes an explicit decision.

## Share the work and protect unfinished input

A script needs a reliable way to tell whether the review finished or needs approval. A person needs the proposed action and enough context to judge it. OURO offers both a structured result and an interactive view of the same work.

A returning window starts with current activity and recent history. Earlier passages remain available without delaying the first useful view. Each window keeps its own navigation and editing state so the user can read a passage in one and draft a reply in another. Once the user submits that reply, every window following the session can see it.

A user editing the limit on parallel tool calls in one window can turn off parallel execution in another. OURO saves that choice immediately so the shared engine can honor it for new work without interrupting calls in progress. The limit remains a draft in the first window. Saving it later leaves parallel execution off.

## Explain what survives an interruption

Losing the engine is more disruptive than closing a window. Live text can disappear before it becomes part of the record. Saved messages, pending decisions and confirmed tool results give the next engine a basis for continuing eligible work.

The user can inspect that record while a model service is unavailable. Continuing with a remote model sends the selected context to that service. Local ownership gives the user control over retention and transfer, along with responsibility for protecting and backing up the home.

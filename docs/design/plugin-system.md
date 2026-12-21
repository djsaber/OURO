# Plugin system

A team wants to review a proposal before the agent changes a project. The review may span several turns and move between windows. Throughout that time, the session needs to remember what is under review and how to respond to feedback. OURO lets a plugin define that behavior and gives the local engine responsibility for its lifetime.

## Let a policy evolve as a whole

The built-in Plan plugin defines what the agent should focus on during planning, which edits are appropriate and what counts as acceptance. A change to the review policy can affect all three. Keeping those choices together gives the policy one owner and lets it evolve without teaching every client how planning works.

The same principle applies beyond conversational modes. A plugin can supply a model connection, decide how to summarize a long conversation or coordinate work across turns. If the engine had to understand every review method and summarization policy, each new approach would require a change to the shared engine. Instead, the engine tracks which contributions are active, who owns them and how they can coexist.

## Distinguish trust in a plugin from its use in a session

Enabling a plugin allows its code to run inside the local engine. Its influence can extend to later requests and other conversations in the same home. OURO separates installation from activation so the user can decide whether to grant that trust.

Enabling Plan in a home leaves the user free to review a proposal in one main session and pursue a goal in another. Within the same session, Plan might ask the agent to wait for feedback while Goal urges it to continue. Plugins can declare when their modes conflict so OURO can keep incompatible policies from governing the same work.

## Change behavior without disrupting work in progress

Suppose the team updates its review policy while the agent is preparing a proposal. Switching rules halfway through could produce a proposal under one policy and judge it under another. Freezing the policy for the entire conversation could keep an old version alive for months.

OURO lets an ongoing request finish with the version it started with. New work can use the replacement once OURO has checked that it works with the user's saved settings. A failed update leaves the working version available. The cost is that two versions and the resources they use can coexist briefly.

## Retire the behavior and preserve the user's work

If the user disables the plugin during a review, hiding the entry point would still leave a session waiting for a decision whose owner is gone. OURO releases the plugin's active modes and withdraws pending work that belongs to them. The user can still read the earlier discussion.

Removing a package also removes its settings. Its private files may contain work the user wants to keep, such as a proposal. Erasing those files takes a separate decision. This protects the user's work and makes cleanup a responsibility that can outlast the installation.

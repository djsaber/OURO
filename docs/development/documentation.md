# Writing project documentation

Write in concise English for a reader who has opened one page directly. State the purpose, the required environment, and the expected result near the start. Explain any term or prerequisite needed to complete the task.

## Choose the right location

- The root README covers installation, a first run, and upgrade commands.
- `docs/guides/` covers user tasks, including setup and recovery.
- `docs/design/` explains the user needs, decisions and trade-offs behind a feature.
- `docs/architecture/` explains ownership, dependencies, and data flow.
- `docs/specs/` defines inputs, outputs, limits, and failure conditions.
- `docs/development/` covers extension and documentation authoring.
- `CONTRIBUTING.md` covers setup, regression tests and performance checks. `RELEASING.md` covers publishing packages.
- A package or tool README explains how to use that component in its own environment.
- The changelog records released behavior. Plans and dated reviews belong under `docs/plans/`.

## Choose a page boundary

Follow a task or decision from start to finish. Keep steps that share a lifecycle together, including setup, failure handling and recovery. For example, a provider account specification covers login, conditional credential writes, refresh and logout. Use headings for individual operations.

Split a topic when it serves a different reader or has an independent contract. A user connecting a provider needs a working setup example. An adapter author needs the request and replay rules. Keep package instructions with the package so they remain usable outside the repository.

## Structure a page

Use a sentence-case title, a short introduction, and descriptive headings. Use numbered steps for ordered work and a flat list for alternatives. Reserve tables for comparisons and lookup. Keep command examples in fenced blocks with a language tag. Use inline code for identifiers, placeholders, and keyboard shortcuts.

Include the facts needed to use the page safely. Keep extended reference material in the page that owns it. Use each directory's `README.md` for its scope, writing conventions and page index. Keep navigation there so readers can understand individual pages without following a chain of links.

## Verify examples

Check flags, defaults, field names, and failure behavior against the current implementation. Run examples in a disposable home. Identify commands that overwrite data, contact a service, or incur charges. Use fictional values and keep secrets out of examples.

When a heading or location changes, check incoming links and index coverage. Package descriptions also need to render correctly outside the checkout.

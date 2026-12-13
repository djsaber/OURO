# Skill discovery and activation

A skill is a directory containing `SKILL.md` and optional resources. Discovery reads only the YAML header of each direct child package. A nonempty string `name` and `description` are required. Unreadable documents, malformed YAML, and missing fields produce diagnostics that identify the file. Loading a selected skill preserves the full text and additional author fields.

## Sources

The native user directory is `<home>/skills`. The home comes from `--home`, `OURO_HOME`, or `~/.ouro`, in that order. The other user sources are `.agents/skills`, `.claude/skills`, and `.codex/skills` under the system user directory. Changing the OURO home leaves those roots in place.

Project sources use `.ouro/skills`, `.agents/skills`, `.claude/skills`, and `.codex/skills` under the selected workspace. Resumed sessions use their saved workspace. A draft without a workspace uses global sources. CLI discovery defaults to the working directory and accepts `--workspace PATH`.

Additional user paths in `skills.paths` resolve relative to the OURO home or use absolute paths. Additional project paths resolve inside the selected workspace. Normalized fixed user paths take precedence over project and duplicate configured roots. Disabling a user root cannot expose it through a project scan.

## Identity and preferences

A package identity combines its source scope and folder name. Fixed scopes include `ouro.user` and `codex.user`. A project scope includes the workspace file URI. A custom root adds its own URI. `ouro skills roots --json` reports the paths and scopes, including missing directories.

Duplicate declarations for the same identity and location merge. Conflicting locations exclude that identity and produce a diagnostic. Distinct packages may share a display name.

`skills.disabled_domains` accepts `agents`, `ouro`, `codex`, and `claude`. `skills.disabled_granularities` accepts `global` and `project`. Both default to empty. Both switches must allow a directory. A package-specific preference in `skills.disabled_packages` follows scope and folder across updates.

An active plugin contributes skills under `plugin:<plugin_id>`. Directory switches do not affect these declarations. Disabling a plugin skill leaves other capabilities active.

## Management and model requests

`ouro skills show`, `enable`, and `disable` use the folder name and default to `ouro.user`. Supply the full `--scope` for other sources. `validate` also accepts a package path. A valid scan needs at least one cataloged package and no loading errors.

Discovery runs when a caller queries the directory, submits explicit references, or prepares a model request. The engine combines enabled packages and active plugin declarations. `<available_skills>` lists names, descriptions, and document paths. A model can read instructions and resolve resources relative to the document. The session's tool restrictions still apply.

## Explicit references

At the start of the composer, `@skill` opens a searchable list. `Space` selects multiple packages, `Enter` accepts them, and `Esc` restores the draft. Filtering uses the open list. A late directory read cannot update a closed menu or another session.

Each draft reference retains scope, folder, and order. Submission resolves the selected files and records their instructions, absolute document paths, and resource directories in the user message. Missing or disabled selections produce an editable error. Input hooks may reject the whole submission.

A single input can combine skills, file references, and text. Accepted input retains its instructions across queuing, retry, and restart. A full fork keeps those instructions. Editing and resubmitting resolves the packages again. Compaction represents covered messages through the summary.

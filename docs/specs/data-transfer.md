# Data transfer

One transfer reads or writes a versioned ZIP archive for one data kind. The CLI and terminal both call `DataTransferService`. Each operation returns the affected entries, conflicts, diagnostics, and any restart instructions.

## Select data

Use `ouro data export` to create an archive and `ouro data import` to restore it. Select a source or destination home with `--home`. Use `--json` for structured results.

```bash
ouro data export --kind sessions --path sessions.zip --home ./.ouro-dev
ouro data import --kind sessions --path sessions.zip --home ./restored
```

The terminal's `/export` command exports the open session. The Data menu handles all kinds. It previews selections from `index.json` or the manifest without opening attachments. Closing the menu leaves the single active transfer running.

- `providers`, `provider-templates`, `mcp`, `agents`, and `prompts` each transfer a complete configuration. An existing nonempty destination requires `--replace`. Agent and prompt revisions advance from the destination revision. Provider import checks references from compaction settings.
- `sessions` accepts repeated `--id` selections. With no selection, export all eligible trees or import all archived trees.
- `skills` transfers complete native user packages under `OURO_HOME/skills`. Select by document path or unambiguous name. Folder names identify destinations. Import requires `SKILL.md` and preserves local enablement choices.

## Validate an archive

Session archives use `manifest.json` with `kind` set to `sessions` and `version` set to 3. The optional version 1 `index.json` must agree with the manifest. Each file has one entry at `resources/<session_id>/<resource_id>/<filename>`, using the filename in its resource row. Imports require this layout. Skill files use `skills/<package>/`.

An archive can contain private tool observations and pending program bindings. The reader validates the submission, parent identity, step order, ownership, active wait, committed prefix and budget bounds. Imported approvals are historical records. The importer removes authorization from pending calls so the destination host can apply its own approval policy.

Import runs no program and does not project historical tool results. Explicit continuation checks the runtime, matches the original requests and accounts for the actual exchange bytes once while rebuilding the program. Only the parent receipt enters model history.

The reader limits the archive to 10,000 entries and 512 MiB uncompressed. It rejects traversal, absolute or reserved paths, links, nonregular files, encryption, duplicates, and case collisions. It checks the inventory against the manifest and writes validated entries into fresh staging space. Each selected resource must match its recorded size and SHA-256 digest.

Literal configuration values and private messages travel with the archive. Managed credential files, resolved environment secrets, external workspace files, installed plugins, scheduled tasks, and the independent billing ledger stay outside it.

## Session trees

A SQLite read transaction selects complete primary trees. A running member blocks export. The selection includes archived sessions and excludes recycled trees. Export streams current files into the ZIP and calculates the length and SHA-256 digest of the exact bytes written. The completed archive is self-contained for session resources.

The bundle includes session metadata, modes and their revisions, input and message records, runs, starts, outcomes, compactions, request snapshots, usage bindings, delegations and files. External plugin and tool references retain their identities.

Selecting a child includes its whole primary tree. An ordinary fork can move without its source. Existing trees are skipped by default. Session import with `--replace` requires all engines for the destination home to stop. It replaces the complete tree, removing destination children absent from the archive. Active targets and cross-tree identity conflicts block replacement.

An absent plugin or model does not prevent reading history. Import preserves external IDs, private state, schema versions, and recorded tool results. It reports unresolved references without activating code. Explicit continuation checks the actual contracts and permissions. A damaged archive fails validation.

## Publication and recovery

Export requires `--replace` to overwrite a file and cannot target managed configuration, sessions, resources, skills, credentials, or locks. Configuration imports validate in staging and recheck conflicts under the destination lock. Skill transfers hold the package lock. A failed replacement restores the affected directories or reports the retained backup if restoration fails.

Import publishes the selected batch inside a SQLite write transaction. A destination identity reserved by a draft with prepared uploads blocks publication. Replacement stages each existing resource directory as a backup. If publication or commit fails, rollback removes the incoming files and restores the original directories. Filesystem and database updates have separate power-loss boundaries.

Skills become available at the next lookup and prompts at the next model request. Other configuration changes may require a restart as indicated in the result.

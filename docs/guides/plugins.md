# Install and manage plugins

An OURO home has one installation and one configuration per plugin ID. A user package runs Python in the engine process when enabled. Use a package whose code you trust.

## Built-in plugins

Use `ouro plugin list` to see which plugins are active and `ouro plugin commands` to see their commands.

| Plugin ID | Purpose | Session command |
|---|---|---|
| `agent_context` | Project instructions and runtime context | — |
| `goal` | Track a session goal | `goal:goal` |
| `plan` | Plan mode and review | `plan:plan` |

## Install and use a command

Start in a directory with no `starter` folder. Create a package, validate it, and enable it in a separate home. The last command should return `Hello, world!`.

```bash
ouro plugin scaffold ./starter --plugin-id dev.example.starter --name "Starter"
ouro plugin validate ./starter --json
ouro plugin install ./starter --home ./.ouro-dev
ouro plugin enable dev.example.starter --home ./.ouro-dev
ouro plugin commands --home ./.ouro-dev
ouro plugin run-command dev.example.starter:hello world --home ./.ouro-dev
```

Use `ouro plugin show dev.example.starter --home ./.ouro-dev` to inspect this installation. A session command also takes `--session SESSION_ID`. A standalone command can run without creating a session. In the TUI, open Plugins to inspect packages or change activation.

## Update or remove an installation

Replace `./updated-starter` with a package containing the same plugin ID. Run the first command to update it. The next two commands disable and uninstall it.

```bash
ouro plugin update dev.example.starter ./updated-starter --home ./.ouro-dev
ouro plugin disable dev.example.starter --home ./.ouro-dev
ouro plugin remove dev.example.starter --home ./.ouro-dev
```

Update checks the package against the owner's saved configuration. When enabled, the engine prepares the candidate registration before publishing it. A failed update leaves the current package available. Requests already using a package finish with the code they acquired. New requests use the published catalog.

Uninstall removes the owner's installation and configuration. Private files stay under `extensions/data/OWNER`. Use `ouro plugin purge-data OWNER --home ./.ouro-dev` only if you also want to delete that directory. Built-in packages support enable and disable.

## Configure a plugin

In the terminal, open Plugins, choose an installed plugin, and open Settings. Edit values in the form or JSON editor. Choose Validate to check the draft and Apply to publish it. If another window changes the installation, reload its settings before reapplying your edits.

To try file editing from the CLI, run these commands from the OURO repository root. Edit `draft.json` after exporting it. Inspect the preview before running the final command.

```bash
ouro plugin install ./examples/plugins/configuration-playground --home ./.ouro-dev
ouro plugin configuration dev.ouro.configuration_playground --home ./.ouro-dev --export ./draft.json
ouro plugin configure dev.ouro.configuration_playground --home ./.ouro-dev --file ./draft.json --preview
ouro plugin configure dev.ouro.configuration_playground --home ./.ouro-dev --file ./draft.json
```

The exported draft contains the owner ID, editing revision, values and credential bindings. Public output masks inline credentials. Explicit export includes their saved values in a private file. An environment reference takes the form `env:VARIABLE`. The plugin resolves it in the engine process.

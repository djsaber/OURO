# Configuration Playground

This example registers the `show-config` session command and a configuration guide skill. The command returns the active label and ordinary settings without contacting a network service. The [schema](configuration.schema.json) includes nested values, conditional fields, collections, and separate credential slots.

## Install and export a draft

Run these commands in PowerShell from the repository root. The plugin starts disabled in a separate OURO home.

```powershell
uv run ouro plugin install ./examples/plugins/configuration-playground --home ./.ouro-dev
uv run ouro plugin configuration dev.ouro.configuration_playground --home ./.ouro-dev --export ./playground-draft.json
```

## Edit settings in the terminal

Run `uv run ouro --home ./.ouro-dev`. Open Plugins, choose Configuration Playground, and select Settings. Use the field editor for simple values or Settings (JSON) for the complete object. Unset field removes a value and allows a default to apply. Set null stores an explicit null. Schema examples are hints.

Press `Enter` on Example key and use `Tab` to switch between KEY and ENV. A synthetic key works here. An environment reference must resolve to a nonempty value in the engine process when the plugin is enabled. Optional key can remain empty.

## Edit the exported file

Keep the plugin ID, digest, and expected revision. Edit `values` and `credential_refs`. Choose one of these two bindings for the example key.

```json
{"credential_refs":{"example_key":"env:OURO_CONFIGURATION_EXAMPLE_KEY"}}
```

```json
{"credential_refs":{"example_key":{"type":"inline","value":"playground-test-key"}}}
```

OURO stores inline keys in a local plain-text file restricted to the current user. Queries and previews mask them. An explicit export includes saved keys, so keep the draft private.

Preview the changes before applying them.

```powershell
uv run ouro plugin configure dev.ouro.configuration_playground --home ./.ouro-dev --file ./playground-draft.json --preview --json
uv run ouro plugin configure dev.ouro.configuration_playground --home ./.ouro-dev --file ./playground-draft.json --json
```

To check validation, try a negative `attempts` value, duplicate `labels`, an extra tuple item, or `"mode": "advanced"` without `advanced_options`. Each should produce an error and leave saved settings intact. If another edit changes the revision, export a fresh draft before applying your changes.

# Faux model protocol

This [provider](plugin.py) sends a fixed text response and a completion event with usage. It needs no credentials or external service.

## Test a custom protocol

Run these commands from the repository root in a disposable home. Replace `<provider_id>` with the ID printed by `provider add`. The protocol becomes available when the plugin is enabled.

```bash
uv run --frozen ouro plugin install ./examples/plugins/faux-provider --home ./.ouro-dev
uv run --frozen ouro plugin enable dev.ouro.examples.faux_provider --home ./.ouro-dev
uv run --frozen ouro provider add "Plugin Faux" --type custom --protocol dev.ouro.examples.faux_provider/providers/faux --home ./.ouro-dev
uv run --frozen ouro provider endpoint add <provider_id> --model faux --default --home ./.ouro-dev
uv run --frozen ouro provider check <provider_id> --home ./.ouro-dev
uv run --frozen ouro run --provider <provider_id> --home ./.ouro-dev "Hello"
```

## Remove the plugin

```bash
uv run --frozen ouro plugin disable dev.ouro.examples.faux_provider --home ./.ouro-dev
uv run --frozen ouro plugin remove dev.ouro.examples.faux_provider --home ./.ouro-dev
```

The provider and endpoint remain configured, but the protocol is unavailable. Conversations and usage records remain in the home.

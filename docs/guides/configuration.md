# Configure OURO

Each home has its own `config/` directory. Use `--home` to select the intended one before making changes. Without an explicit path, OURO uses `OURO_HOME` or `~/.ouro`. Commands and terminal menus validate changes before saving them.

## Find a setting

- `config.json` holds tool permissions, execution limits, budgets, queued input, compaction, and skill discovery.
- `providers.json` holds model providers, endpoints, default routes, and credential references.
- `provider-templates.json` holds the local template catalog and update metadata.
- `mcp.json` defines external tool servers.
- `agents.json` defines agents and delegation rules.
- `prompts.json` contains replacement and additional instructions.
- `tui.json` stores display preferences, draft settings, and recent choices.

Use `ouro config --help` to find a command. If a file fails validation, check the path and field in the error before restoring a backup. Configuration output can contain local paths, personal instructions, and credential references.

## Change output limits

The model endpoint and the compaction summary have separate output limits. Use `ouro provider show --home ./.ouro-dev` to identify the provider and endpoint. Replace both placeholders below to clear the endpoint limit and return summary sizing to automatic mode.

```bash
ouro provider endpoint update <provider_id> <endpoint_id> --max-output-tokens none --home ./.ouro-dev
ouro config compaction --max-output-tokens auto --home ./.ouro-dev
```

The model and protocol can still impose limits. Saving a setting leaves active requests and completed tool actions intact. Sessions, delegated work, and scheduled tasks may have explicit settings of their own.

## Customize the prompt

An enabled replacement supplies the base instruction. With no active replacement, OURO uses the default. Enabled additions follow in order. Descriptions help identify entries in the editor. The model receives the text.

```bash
ouro config prompt --help
ouro config prompt add addition --home ./.ouro-dev --description "Answer style" --text "Give the conclusion first and then the evidence." --enabled
ouro config prompt list --home ./.ouro-dev
```

In the terminal, press `Ctrl+P` and open Prompts to review or disable an entry.

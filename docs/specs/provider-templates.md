# Local provider templates

OURO keeps a local catalog at `config/provider-templates.json` in each home. A template describes a provider that can be created. It includes connection defaults, credential suggestions, endpoints, and model capabilities. An existing provider is an independent instance.

## File format

The catalog maps `template_id` to a template. The following abbreviated example illustrates schema version 7. Its endpoint list and fingerprint are illustrative.

```json
{
  "schema_version": 7,
  "templates": {
    "openai": {
      "template_id": "openai",
      "display_name": "OpenAI",
      "provider_type": "openai",
      "protocol": "openai-responses",
      "auth_driver": "static",
      "credential_env": "OPENAI_API_KEY",
      "base_url": "https://api.openai.com/v1",
      "default_endpoint": "gpt-6.2-sol",
      "revision": 13,
      "endpoints": [
        {
          "endpoint_id": "gpt-6.2-sol",
          "display_name": "GPT-6.2 Sol",
          "model_id": "gpt-6.2-sol"
        }
      ],
      "meta": {
        "origin": "inline",
        "baseline_revision": 13,
        "baseline_fingerprint": "sha256:…",
        "deprecated": false,
        "enabled": true
      }
    }
  }
}
```

A schema version describes the whole file layout. A template revision describes one shipped definition. The metadata has five fields.

- `origin` identifies a shipped (`inline`) or user-defined (`custom`) entry.
- `baseline_revision` records the most recent shipped revision considered.
- `baseline_fingerprint` records the normalized shipped content against which local changes are detected.
- `deprecated` marks a shipped entry withdrawn from the installed catalog.
- `enabled` is a user preference. A disabled entry stays on disk but is unavailable for creation.

Custom entries have no shipped baseline. The fingerprint excludes template metadata. Normalization treats equivalent representations consistently. Unknown or changed business fields are handled conservatively to preserve local edits.

## Initialization and validation

The first load materializes the shipped definitions, their revisions, and fingerprints. New entries start enabled. The reader checks the root structure, template identity, connection, endpoint collection, and default endpoint. A bad entry produces a diagnostic without discarding valid neighbors.

For an older supported file layout, OURO first copies the original to `provider-templates.backup-v<version>-<unique-id>.json` in the same directory and then builds the current catalog. A failed backup or replacement preserves the original. A newer unsupported schema stays untouched.

Invalid JSON or inaccessible storage causes a diagnostic and an in-memory fallback to the installed definitions. Repair the file at its original path. The loader does not replace an unreadable file with defaults.

## Content updates

Loading a current-format catalog compares entries independently.

- A missing shipped entry is added. Deleting a shipped template by hand therefore does not suppress it. Disable it instead.
- Missing baseline metadata leaves the entry unchanged. Equal or lower shipped revisions require no update.
- For a newer shipped revision, an unchanged entry receives the new definition and baseline. Its enabled flag survives.
- A locally edited entry keeps all its business fields. The loader advances the acknowledged revision and retains the comparison fingerprint. The same revision does not prompt on every load.
- A withdrawn shipped entry remains on disk with its deprecation flag. Reintroduction clears the flag. A new shipped ID that conflicts with a custom entry leaves the custom version in place and issues a warning.

Updates apply to whole entries. A failed write leaves the prior baseline available for retry. Removing a custom entry deletes it permanently.

## Reset an instance

`ouro provider reset <provider_id>` uses the installed definition bound to that instance. It can remove custom endpoints while preserving provider identity and credentials. Editing the local template file does not change an existing instance or verify remote access.

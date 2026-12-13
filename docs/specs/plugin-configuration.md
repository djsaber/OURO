# Plugin configuration

Each installed package owns one settings record. Updating the package retains its settings and private data. Uninstalling removes the settings record. A subsequent install starts with its own configuration.

## Static discovery

An optional `configuration.schema.json` in the package root defines the settings form and validation contract. Discovery reads this document without executing package code. The schema uses JSON Schema Draft 2020-12 with local references. Settings are finite JSON objects. The schema adapter applies deterministic defaults, preserves explicit nulls and reports field paths for invalid values. The same adapter serves preview, save and activation.

## Values and constraints

The root schema explicitly declares an object. Fields accept all finite JSON values. The validator preserves object keys, numbers, empty values and explicit nulls. It supports arrays and tuples, dynamic properties, local and recursive references, boolean schemas, combinations, conditional and dependent schemas, and the rules for unevaluated properties and items. Required vocabularies must be supported.

Format keywords provide editing hints. Titles, examples and descriptions are plain display text. Authorization and secret handling use explicit settings and credential slots.

Scalar controls edit values directly. For structures without a dedicated control, the host offers a complete JSON editor. Both paths submit the same whole object. A package checks runtime requirements such as account permissions where it uses the configured resource.

## Defaults

Package callbacks receive a recursively read-only configuration. `context.config_values()` returns a detached JSON object for command or tool output. Required slots must resolve before package code loads.

Normalization works on a detached object. It fills absent properties with declared defaults and follows local references. It creates a missing parent only when the parent itself has a default. It traverses existing array items without creating elements.

Defaults inside alternative or conditional branches serve as suggestions. Explicit false, zero, null and empty values survive normalization and undergo ordinary validation. The schema must have finite, consistent defaults that satisfy the applicable constraints.

A draft replaces the complete values and credential maps. A disabled package can await required settings. Activation and configuration publication require a valid candidate.

## Composite schema example

This schema defaults to an empty list of entries in basic mode. Extended mode requires a limits object. Each entry contains either text or a string and number pair.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {
    "mode": {"enum": ["basic", "extended"], "default": "basic"},
    "entries": {
      "type": "array",
      "items": {"$ref": "#/$defs/entry"},
      "default": []
    },
    "limits": {
      "type": "object",
      "propertyNames": {"pattern": "^[a-z][a-z0-9_]*$"},
      "additionalProperties": {"type": ["integer", "null"], "minimum": 0}
    }
  },
  "required": ["mode", "entries"],
  "additionalProperties": false,
  "if": {"properties": {"mode": {"const": "extended"}}, "required": ["mode"]},
  "then": {"required": ["limits"]},
  "$defs": {
    "entry": {
      "oneOf": [
        {
          "type": "object",
          "properties": {
            "kind": {"const": "text"},
            "value": {"type": "string", "minLength": 1}
          },
          "required": ["kind", "value"],
          "additionalProperties": false
        },
        {
          "type": "object",
          "properties": {
            "kind": {"const": "pair"},
            "value": {
              "type": "array",
              "prefixItems": [{"type": "string"}, {"type": "number"}],
              "items": false,
              "minItems": 2
            }
          },
          "required": ["kind", "value"],
          "additionalProperties": false
        }
      ]
    }
  }
}
```

## Credential bindings

The schema may declare `x-ouro-credentials`, an object keyed by package-local slot. Each slot can supply a title, description and required flag. A host saves either an `env:NAME` reference or an inline credential for the slot. `context.credential(slot)` resolves the binding for the running package. Public configuration output masks inline values. An explicit private export includes the bindings so the owner can edit and reimport a complete draft.

## Editing and publication

The editor captures the owner and its current revision. A draft contains the complete values object and credential bindings. Preview returns field-specific issues, normalized values and whether applying the draft changes the settings.

Save compares the revision at publication time. A stale editor can reload the current settings. Configuration for a disabled package is stored locally. Saving for an active package prepares its registration and publishes the catalog and settings together. A failed candidate leaves the current registration usable. The next run attempt sees the published capabilities.

The CLI exposes `plugin configuration OWNER` and `plugin configure OWNER`. The TUI uses the same shared local engine for editing and preview. The form supports typed scalar controls and JSON editing for compound values. Validation and save failures keep the draft available to the user.

# Dynamic records

This example changes a tool's input schema from a session command. Install `examples/plugins/dynamic-records` and enable `dev.ouro.examples.dynamic_records` in the same OURO home.

The initial `RecordData` tool requires a title. Use `/record-fields title,author` to publish two required string fields. The plugin calls `invalidate_tools()` so the next model request sees the updated schema. Use `/record-fields off` to withdraw the tool.

Each accepted record appends a row to the calling session's `records` mode. The [implementation](plugin.py) shows how discovery and session edits work together.

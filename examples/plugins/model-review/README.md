# Model review

This standalone command asks a selected model to check text for factual gaps and suggest concise improvements. It needs a configured model route and can incur usage charges. The engine records usage against the plugin without creating a conversation.

From the repository root, use the same home for setup and execution. Configure a default model in that home first.

```bash
uv run --frozen ouro plugin install examples/plugins/model-review --home ./.ouro-dev
uv run --frozen ouro plugin enable dev.ouro.examples.model_review --home ./.ouro-dev
uv run --frozen ouro plugin run-command dev.ouro.examples.model_review:model-review "default The draft is ready for release." --home ./.ouro-dev
```

Replace `default` with `provider_id/endpoint_id` to choose a specific route. The command needs both a route and nonempty text.

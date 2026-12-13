# Built-in provider presets

A preset supplies a connection, credential hint, model catalog, and endpoint defaults. Inspect the catalog for the selected home before creating a provider.

```bash
ouro provider templates
ouro provider templates openai --json
ouro provider templates anthropic --json
```

Template metadata describes the local configuration. It cannot establish model availability, pricing, or account permissions. Check the base URL and credential binding before sending data. The environment variable name in a template is a suggestion.

## Choose a connection

`openai` uses static API credentials. `openai-codex` uses managed browser login and a subscription service policy. Both can use Responses. A subscription request may reserve output locally without sending a server limit.

OpenCode Go has three templates. Choose `opencode-go` for Chat Completions, `opencode-go-responses` for Responses, or `opencode-go-messages` for Messages. Each supplies the corresponding endpoint path and session headers.

## Check capabilities

Inspect each endpoint's declared image, audio, video, and reasoning controls. The protocol and service must both accept the data. OURO resolves context headers when the request starts.

Editing the catalog affects future creation. Existing instances retain their settings until edited or reset. The shipped definitions and revision metadata live in `ouro/config/provider_templates/`.

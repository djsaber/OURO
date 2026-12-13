# DeepSeek Search

This example adds two read-only tools to the OURO engine. `deepseek__search` returns ranked results and optional excerpts. `deepseek__fetch` retrieves the Markdown content of one public page. Both send requests to the configured service.

## Install and enable

Set `DEEPSEEK_API_KEY` in the environment that runs the engine. Run the following PowerShell commands from the repository root. They install the plugin in a separate home and bind its credential by environment variable.

```powershell
uv run --frozen ouro plugin install ./examples/plugins/deepseek-search --home ./.ouro-dev --json
uv run --frozen ouro plugin configure dev.ouro.examples.deepseek_search --home ./.ouro-dev --values '{}' --credentials '{"deepseek_api_key":"env:DEEPSEEK_API_KEY"}' --json
uv run --frozen ouro plugin enable dev.ouro.examples.deepseek_search --home ./.ouro-dev --json
```

## Configuration

The `deepseek_api_key` slot also accepts a saved key. Keep credentials out of the package and protect exported drafts. Use a trusted HTTPS base URL. It receives the credential for both tools.

| Field | Default | Meaning |
|---|---|---|
| `base_url` | `https://api.deepseek.com` | DeepSeek API root used by both tools. Do not append `/v1` or an endpoint path. |
| `timeout_seconds` | `30` | Total time budget for one call, including retries. Range: 1-120. |
| `max_retries` | `2` | Additional attempts for retryable failures. Range: 0-5. |
| `default_count` | `10` | Result count used when the search tool omits `count`. Range: 1-50. |
| `default_need_content` | `false` | Whether search returns page content when the tool omits `need_content`. |
| `max_content_chars` | `4000` | Per-result content limit in model-visible search output. Range: 500-20000. |

The `--values` option replaces the settings object. Omitted fields return to their defaults. The following example requests page content and fewer results.

```powershell
uv run --frozen ouro plugin configure dev.ouro.examples.deepseek_search --home ./.ouro-dev --values '{"base_url":"https://api.deepseek.com","timeout_seconds":45,"default_count":8,"default_need_content":true}' --credentials '{"deepseek_api_key":"env:DEEPSEEK_API_KEY"}' --json
```

## Tool behavior

Search requires `query`. Optional fields include `count`, `need_content`, and `ori_question` for the original wording of a reformulated query. Search operators include `site:`, `-site:`, `-term`, quoted phrases, `lang:`, `after:`, and `before:`. Fetch requires an absolute HTTP or HTTPS URL with a host and no embedded credentials.

The plugin limits search excerpts per result. Fetch a specific page for longer content. Each enabled instance uses a pooled HTTP client. Search retries transport errors and HTTP 408, 429, and 5xx responses within a bounded delay. Failures include the available service status. Results expose metadata separately from model-visible text. The plugin keeps no local search cache.

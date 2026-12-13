# Tavily Search

This example adds four read-only tools for search, page extraction, crawling, and URL discovery. Requests go to the configured Tavily service and may consume credits. Check the selected depth and page limit before using the tools.

## Install and enable

Set `TAVILY_API_KEY` in the engine environment. Run the following PowerShell commands from the repository root to install the package in a separate home and bind its credential.

```powershell
uv run --frozen ouro plugin install ./examples/plugins/tavily-search --home ./.ouro-dev --json
uv run --frozen ouro plugin configure dev.ouro.examples.tavily_search --home ./.ouro-dev --values '{}' --credentials '{"tavily_api_key":"env:TAVILY_API_KEY"}' --json
uv run --frozen ouro plugin enable dev.ouro.examples.tavily_search --home ./.ouro-dev --json
```

## Configuration

The `tavily_api_key` credential accepts an environment reference or a stored key. Use a trusted HTTPS base URL. A configuration update replaces the ordinary settings object, so include every value you want to retain.

| Field | Default | Meaning |
|---|---|---|
| `base_url` | `https://api.tavily.com` | Tavily API root used by all four tools. Do not append an endpoint path. |
| `timeout_seconds` | `30` | Total time budget for one Search or Extract call, including retries. Range: 1-120. |
| `site_timeout_seconds` | `180` | Total client-side time budget for one Crawl or Map call. Range: 10-300. |
| `max_retries` | `2` | Additional attempts for retryable failures. Range: 0-5. |
| `default_max_results` | `10` | Maximum results used when `max_results` is omitted. Range: 1-20. |
| `default_search_depth` | `basic` | Search depth used when `search_depth` is omitted. |
| `chunks_per_source` | `3` | Content chunks per search result. Range: 1-3. |
| `default_extract_depth` | `basic` | Extraction depth used when `extract_depth` is omitted. |
| `default_format` | `markdown` | Extracted content format used when `format` is omitted. |

This example sets a 45-second timeout and uses advanced search with up to eight results.

```powershell
uv run --frozen ouro plugin configure dev.ouro.examples.tavily_search --home ./.ouro-dev --values '{"base_url":"https://api.tavily.com","timeout_seconds":45,"default_max_results":8,"default_search_depth":"advanced"}' --credentials '{"tavily_api_key":"env:TAVILY_API_KEY"}' --json
```

## Tool behavior

- `tavily__search` requires `query`. It accepts result limits, search depth, topic, date and domain filters, and an optional generated answer. Date filters exclude pages with no detectable publication date.
- `tavily__extract` accepts 1 to 20 absolute HTTP or HTTPS URLs. A query selects ranked chunks, with up to five per URL. Partial results distinguish successful and failed URLs. If all fail, the tool reports an error.
- `tavily__crawl` extracts pages from a root URL. Depth ranges from 1 to 5 and breadth from 1 to 500. Defaults are depth 1, breadth 20, and a 50-page limit. Optional instructions, path and domain filters, and external link settings constrain traversal.
- `tavily__map` discovers URLs from a root without extracting page content.

Each enabled instance uses a pooled HTTP client. Transport errors and HTTP 408, 429, and 5xx responses can retry within a bounded delay. Authentication and account limit errors are reported separately. Reduce the number of pages when output reaches the tool result limit. The plugin keeps no local cache.

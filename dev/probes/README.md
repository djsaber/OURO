# Codex subscription probe

This tool checks login, one token refresh, and four model requests for a specified account and model. It keeps tokens in memory and leaves OURO configuration and sessions untouched. Each invocation needs a fresh login.

## Offline checks

From a checkout with uv and the locked development environment, inspect the options and run the production authentication and replay tests offline.

```bash
uv run --frozen python -m dev.probes.openai_codex --help
uv run --frozen pytest -q tests/auth/test_openai_driver.py tests/providers/test_openai_responses.py
```

## Live requests

`--live` authorizes real login and requests that may consume quota. Replace `<model_id>` with a model available to your account. Choose one method.

```bash
uv run --frozen python -m dev.probes.openai_codex --live --method device --model <model_id>
uv run --frozen python -m dev.probes.openai_codex --live --method browser --model <model_id> --open-browser
```

## Production adapter

`--adapter` exercises the Responses adapter and replay across refresh. The output token setting reserves local capacity. The subscription policy omits that limit from the request.

```bash
uv run --frozen python -m dev.probes.openai_codex --live --method browser --model <model_id> --adapter --max-output-tokens 8192 --open-browser
```

## Scope

The result covers only the tested account, endpoint, model, and parameters. Device login is experimental and available through the probe. The application uses browser login. Remove account identifiers, authorization URLs, and device codes before sharing diagnostics.

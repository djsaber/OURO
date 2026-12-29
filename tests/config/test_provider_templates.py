from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from ouro.config import (
    ProviderEndpointConfig,
    ProviderTemplate,
    get_provider_template,
    provider_templates,
)
from ouro.config.provider_models import INTEGRATED_PROVIDER_TYPES
from ouro.kernel.errors import ConfigError


def _template(**updates: object) -> ProviderTemplate:
    endpoint = ProviderEndpointConfig(endpoint_id="default", model_id="model")
    values: dict[str, object] = {
        "template_id": "example",
        "display_name": "Example",
        "description": "Example provider template.",
        "provider_type": "custom",
        "protocol": "openai-chat-completions",
        "credential_env": "EXAMPLE_API_KEY",
        "base_url": "https://example.test/v1",
        "api_path": "/chat/completions",
        "default_endpoint": "default",
        "endpoints": (endpoint,),
        "documentation_url": "https://example.test/docs",
        "verified_on": "2026-07-14",
    }
    values.update(updates)
    return ProviderTemplate.model_validate(values)


def test_builtin_provider_templates_materialize_model_catalogs() -> None:
    templates = {template.template_id: template for template in provider_templates()}
    assert set(templates) == set(INTEGRATED_PROVIDER_TYPES)

    for template_id, template in templates.items():
        assert template.provider_type == template_id
        assert template.protocol in {
            "openai-chat-completions",
            "anthropic-messages",
            "openai-responses",
        }
        assert template.display_name.strip()
        assert template.endpoint().model_id == template.default_endpoint
        assert date.fromisoformat(template.verified_on).isoformat() == template.verified_on
        for endpoint in template.endpoints:
            assert endpoint.display_name
            assert endpoint.endpoint_id == endpoint.model_id
            if template_id in {"deepseek", "doubao", "glm", "kimi", "minimax", "qwen"}:
                assert endpoint.reasoning_text_field == "reasoning_content"


def test_openai_templates_project_api_only_and_subscription_endpoints() -> None:
    api = get_provider_template("openai")
    codex = get_provider_template("openai-codex")
    api_model_ids = {endpoint.model_id for endpoint in api.endpoints}
    codex_model_ids = {endpoint.model_id for endpoint in codex.endpoints}
    assert codex.default_endpoint in codex_model_ids
    assert "gpt-5.5" in api_model_ids and "gpt-5.5" not in codex_model_ids
    assert codex_model_ids <= api_model_ids


def test_go_catalog_uses_documented_native_routes() -> None:
    chat = get_provider_template("opencode-go")
    responses = get_provider_template("opencode-go-responses")
    messages = get_provider_template("opencode-go-messages")
    routes = {
        endpoint.model_id: template.template_id
        for template in (chat, responses, messages)
        for endpoint in template.endpoints
    }
    assert len(routes) == sum(len(template.endpoints) for template in (chat, responses, messages))


def test_provider_template_requires_a_resolvable_default_endpoint() -> None:
    with pytest.raises(ValidationError, match="default endpoint not found"):
        _template(default_endpoint="missing")


def test_provider_template_requires_at_least_one_endpoint() -> None:
    with pytest.raises(ValidationError, match="at least one endpoint"):
        _template(endpoints=())


def test_provider_template_rejects_duplicate_endpoint_ids() -> None:
    endpoint = ProviderEndpointConfig(endpoint_id="default", model_id="model")

    with pytest.raises(ValidationError, match="endpoint ids must be unique"):
        _template(endpoints=(endpoint, endpoint))


def test_provider_template_endpoint_lookup_is_typed() -> None:
    template = _template()

    assert template.endpoint().model_id == "model"
    assert template.endpoint("default").endpoint_id == "default"

    with pytest.raises(ConfigError, match="provider template endpoint not found"):
        template.endpoint("missing")

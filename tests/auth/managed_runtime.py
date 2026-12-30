from datetime import UTC, datetime

import pytest

from ouro.auth.managed_requests import RequestTarget
from ouro.config import provider_models
from ouro.config.provider_models import ProviderConnectionSpec, ProviderTypeSpec
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.provider_routing import ProviderServicePolicy
from tests.auth import driver_fixtures as fixtures


@pytest.fixture
def managed_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(fixtures, "NOW", datetime.now(UTC))
    drivers = (fixtures.BrowserFixtureDriver(), fixtures.DeviceFixtureDriver())
    monkeypatch.setitem(
        provider_models._PROVIDER_TYPE_SPECS,
        "custom",
        ProviderTypeSpec(
            "custom",
            ProviderConnectionSpec("openai-chat-completions"),
            tuple(
                ProviderConnectionSpec("openai-chat-completions", d.descriptor.driver_id, "fixture")
                for d in drivers
            ),
        ),
    )
    policies = (
        ProviderServicePolicy("fixture", (RequestTarget("https://fixture.invalid", "/api"),)),
    )
    configs = ProviderConfigManager(tmp_path)
    provider = configs.create_provider(
        display_name="Subscription",
        provider_type="custom",
        protocol="openai-chat-completions",
        auth_driver="fixture-browser",
        base_url="https://fixture.invalid/api",
    )
    endpoint_ids = {}
    for endpoint in ("chat", "summary", "child"):
        configured = configs.create_endpoint(
            provider.provider_id, model_id=endpoint, supports_streaming=False
        )
        endpoint_ids[endpoint] = configured.endpoint_id
    configs.set_default_route(provider.provider_id, endpoint_ids["chat"])
    RuntimeSettingsResolver(tmp_path).update_compaction_model(
        provider_id=provider.provider_id, endpoint_id=endpoint_ids["summary"]
    )
    requests = []

    class Transport:
        async def post_json(self, **request):
            requests.append(request)
            return {
                "choices": [
                    {"message": {"content": "<summary>ok</summary>"}, "finish_reason": "stop"}
                ]
            }

        async def aclose(self):
            pass

    monkeypatch.setattr(
        "ouro.providers.http_provider.HttpxProviderHTTPTransport",
        Transport,
    )
    return configs, drivers, policies, requests

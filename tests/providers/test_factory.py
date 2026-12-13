from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast

import httpx
import pytest

from ouro.config import (
    ProviderConfigManager,
    ProviderRuntimeOptions,
    openai_chat_completions_effort_reasoning,
    reasoning_effort_preset,
)
from ouro.kernel.errors import ConfigError
from ouro.kernel.reasoning import ReasoningRequest
from ouro.providers import (
    AnthropicMessagesProvider,
    OpenAIChatCompletionsProvider,
    build_runtime_adapter,
)
from ouro.providers.authentication import ProviderRequestPolicy
from ouro.providers.http_transport import HttpxProviderHTTPTransport
from ouro.serialization.messages import ModelMessage
from ouro.serialization.provider import ProviderContext
from tests.providers.responses_fixtures import message, terminal


def test_factory_rejects_unknown_protocol_before_looking_up_media_encodings():
    with pytest.raises(ConfigError, match="unsupported provider protocol: unknown"):
        build_runtime_adapter(ProviderRuntimeOptions(protocol="unknown"))


@pytest.mark.parametrize("protocol", ["openai-chat-completions", "anthropic-messages"])
def test_non_responses_protocols_reject_a_developer_prompt_role(protocol):
    with pytest.raises(
        ConfigError, match="system_prompt_message_role requires the Responses protocol"
    ):
        build_runtime_adapter(
            ProviderRuntimeOptions(
                protocol=protocol,
                model="fixture",
                base_url="https://fixture.invalid",
                max_output_tokens=1024,
                system_prompt_message_role="developer",
            )
        )


@pytest.mark.parametrize(
    "protocol", ["openai-responses", "openai-chat-completions", "anthropic-messages"]
)
@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_all_protocols_reject_invalid_timeout_before_building_adapter(protocol, timeout):
    with pytest.raises(ConfigError, match="positive and finite"):
        build_runtime_adapter(
            ProviderRuntimeOptions(
                protocol=protocol,
                model="fixture",
                base_url="https://fixture.invalid",
                timeout=timeout,
            )
        )


@pytest.mark.parametrize(
    ("protocol", "limit_field"),
    [
        ("openai-responses", "max_output_tokens"),
        ("openai-chat-completions", "max_tokens"),
    ],
)
@pytest.mark.parametrize("supports_limit", [False, True])
@pytest.mark.parametrize("billing_mode", ["subscription", "usage_based"])
async def test_output_limit_follows_service_capability_not_billing_or_auth(
    monkeypatch, protocol, limit_field, supports_limit, billing_mode
):
    payloads = []

    def respond(request):
        payloads.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer fixture-key"
        return httpx.Response(
            200,
            json=terminal([message()])["response"]
            if protocol == "openai-responses"
            else {"choices": [{"message": {"role": "assistant", "content": "hello"}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(
            "ouro.providers.http_provider.HttpxProviderHTTPTransport",
            lambda: HttpxProviderHTTPTransport(client),
        )
        adapter = build_runtime_adapter(
            ProviderRuntimeOptions(
                protocol=protocol,
                model="fixture",
                base_url="https://fixture.invalid",
                api_key="fixture-key",
                supports_streaming=False,
                max_output_tokens=1024,
            ),
            request_policy=ProviderRequestPolicy(
                billing_mode=billing_mode, supports_output_limit=supports_limit
            ),
        )
        try:
            for override in (None, 512):
                events = [
                    event
                    async for event in adapter.with_output_limit(override).stream(
                        ProviderContext(
                            tools=[], messages=[ModelMessage.text(role="user", text="hello")]
                        ),
                    )
                ]
                assert events[-1].type == "done"
                assert not any(event.type == "error" for event in events)
                if supports_limit and override is not None:
                    assert payloads[-1][limit_field] == override
                else:
                    assert limit_field not in payloads[-1]
                assert adapter.model.max_output_tokens == 1024
        finally:
            await adapter.provider.close()


def test_messages_rejects_service_without_its_required_output_limit():
    with pytest.raises(ValueError, match="Messages protocol requires a request output limit"):
        build_runtime_adapter(
            ProviderRuntimeOptions(
                protocol="anthropic-messages",
                model="fixture",
                base_url="https://fixture.invalid",
            ),
            request_policy=ProviderRequestPolicy(supports_output_limit=False),
        )


@pytest.mark.parametrize(
    "protocol", ["openai-chat-completions", "anthropic-messages", "openai-responses"]
)
async def test_billing_mode_comes_from_service_declaration_not_static_key(protocol):
    options = ProviderRuntimeOptions(
        protocol=protocol,
        provider_id="custom",
        model="model",
        base_url="https://fixture.invalid",
        api_key="fixture-key",
    )
    unknown = build_runtime_adapter(options)
    declared = build_runtime_adapter(
        options, request_policy=ProviderRequestPolicy(billing_mode="usage_based")
    )
    try:
        assert unknown.model.billing_mode == "unknown"
        assert declared.model.billing_mode == "usage_based"
    finally:
        await unknown.provider.close()
        await declared.provider.close()


class CapturingTransport:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def post_json(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        self.requests.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}


class AnthropicCapturingTransport(CapturingTransport):
    async def post_json(self, **kwargs) -> dict[str, Any]:
        self.requests.append(dict(kwargs))
        return {"type": "message", "content": [{"type": "text", "text": "ok"}]}


def test_factory_uses_ad_hoc_provider_identity_and_preserves_zero_temperature() -> None:
    adapter = build_runtime_adapter(
        ProviderRuntimeOptions(
            protocol="openai-chat-completions",
            model="test-model",
            base_url="https://example.test/v1/",
            temperature=0,
        )
    )

    assert adapter.model.provider_id == "openai-chat-completions"
    assert adapter.model.temperature == 0
    provider = cast(OpenAIChatCompletionsProvider, adapter.provider)
    assert provider.base_url == "https://example.test/v1"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (ProviderRuntimeOptions(timeout=0), "timeout"),
        (ProviderRuntimeOptions(context_window=0), "context_window"),
    ],
)
def test_factory_rejects_zero_instead_of_replacing_it_with_a_default(
    options: ProviderRuntimeOptions,
    message: str,
) -> None:
    with pytest.raises(ConfigError, match=message):
        build_runtime_adapter(options)


def test_runtime_credential_override_wins_over_configured_reference(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("CONFIGURED_KEY", "configured")
    monkeypatch.setenv("RUNTIME_KEY", "runtime")
    manager = ProviderConfigManager(tmp_path)
    provider = manager.create_provider(
        display_name="GLM",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
        api_key_env="CONFIGURED_KEY",
    )
    manager.create_endpoint(provider.provider_id, model_id="glm-test", make_default=True)

    options = manager.resolve_runtime_options(
        ProviderRuntimeOptions(provider_id=provider.provider_id, api_key_env="RUNTIME_KEY")
    )
    adapter = build_runtime_adapter(options)

    assert isinstance(adapter.provider, OpenAIChatCompletionsProvider)
    assert adapter.provider.api_key == "runtime"


@pytest.mark.parametrize(
    "options",
    [
        ProviderRuntimeOptions(reasoning_request=ReasoningRequest(mode="enabled")),
        ProviderRuntimeOptions(
            reasoning=openai_chat_completions_effort_reasoning(
                supported_efforts=("low",),
                default=ReasoningRequest(mode="enabled", effort="low"),
            ),
            reasoning_request=ReasoningRequest(mode="enabled", effort="high"),
        ),
    ],
)
def test_factory_rejects_unfulfillable_reasoning_requests(
    options: ProviderRuntimeOptions,
) -> None:
    with pytest.raises(ConfigError):
        build_runtime_adapter(options)


@pytest.mark.asyncio
async def test_configured_endpoint_drives_model_metadata_and_provider_request(tmp_path) -> None:
    manager = ProviderConfigManager(tmp_path)
    provider_config = manager.create_provider(
        display_name="GLM",
        provider_type="custom",
        protocol="openai-chat-completions",
        provider_options={"seed": 1, "tool_choice": "none", "top_p": 0.8},
    )
    endpoint = manager.create_endpoint(
        provider_config.provider_id,
        model_id="glm-reasoning",
        base_url="https://example.test/v1/",
        api_path="responses/chat",
        temperature=0.2,
        context_window=200_000,
        max_output_tokens=16_000,
        supports_tools=False,
        supports_image_input=True,
        supports_streaming=False,
        supports_structured_output=True,
        reasoning=openai_chat_completions_effort_reasoning(
            supported_efforts=("low", "high"),
            default=ReasoningRequest(mode="enabled", effort="high"),
        ),
        request_options={"seed": 7},
        make_default=True,
    )
    options = manager.resolve_runtime_options(
        ProviderRuntimeOptions(
            provider_id=provider_config.provider_id,
            endpoint_id=endpoint.endpoint_id,
        )
    )
    adapter = build_runtime_adapter(options)
    provider = cast(OpenAIChatCompletionsProvider, adapter.provider)
    transport = CapturingTransport()
    provider.transport = transport

    events = [
        event
        async for event in adapter.stream(
            ProviderContext(
                tools=[],
                system_prompt="System instructions.",
                messages=[ModelMessage.text(role="user", text="hello")],
            )
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    assert adapter.model.endpoint_id == endpoint.endpoint_id
    assert adapter.model.context_window == 200_000
    assert adapter.model.supports_image_input is True
    assert adapter.model.supports_structured_output is True
    payload = transport.requests[0]["payload"]
    assert transport.requests[0]["url"] == "https://example.test/v1/responses/chat"
    assert payload["messages"][0] == {
        "role": "system",
        "content": "System instructions.",
    }
    assert payload["temperature"] == 0.2
    assert payload["max_tokens"] == 16_000
    assert payload["reasoning_effort"] == "high"
    assert payload["stream"] is False
    assert payload["seed"] == 7
    assert payload["tool_choice"] == "none"
    assert payload["top_p"] == 0.8
    assert "tools" not in payload


def test_factory_rejects_request_fields_owned_by_protocol_adapter() -> None:
    with pytest.raises(ConfigError, match="protocol-owned fields: messages, model"):
        build_runtime_adapter(
            ProviderRuntimeOptions(
                protocol="openai-chat-completions",
                model="test-model",
                base_url="https://example.test/v1",
                extra={"messages": [], "model": "wrong-model"},
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "reasoning", "intent", "expected"),
    [
        (
            "openai-chat-completions",
            reasoning_effort_preset("thinking-toggle"),
            ReasoningRequest(mode="disabled"),
            {"thinking": {"type": "disabled"}},
        ),
        (
            "anthropic-messages",
            reasoning_effort_preset("anthropic-messages-adaptive-effort"),
            ReasoningRequest(mode="enabled", effort="xhigh"),
            {
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": "xhigh"},
            },
        ),
    ],
)
async def test_custom_compatible_endpoint_encodes_declared_reasoning_profile(
    protocol,
    reasoning,
    intent,
    expected,
) -> None:
    adapter = build_runtime_adapter(
        ProviderRuntimeOptions(
            protocol=protocol,
            provider_id="custom",
            model="custom-model",
            max_output_tokens=1024,
            base_url="https://example.test/v1",
            supports_streaming=False,
            reasoning=reasoning,
            reasoning_request=intent,
        )
    )
    provider = adapter.provider
    assert isinstance(provider, (AnthropicMessagesProvider, OpenAIChatCompletionsProvider))
    transport = (
        AnthropicCapturingTransport()
        if isinstance(provider, AnthropicMessagesProvider)
        else CapturingTransport()
    )
    provider.transport = transport

    events = [
        event
        async for event in adapter.stream(
            ProviderContext(
                tools=[], messages=[ModelMessage.text(role="user", text="hello")]
            )
        )
    ]

    assert [event.type for event in events] == [
        "text_delta",
        *(["continuation"] if protocol == "anthropic-messages" else []),
        "done",
    ]
    payload = transport.requests[0]["payload"]
    for key, value in expected.items():
        assert payload[key] == value


@pytest.mark.asyncio
async def test_ad_hoc_openai_chat_completions_uses_protocol_default_api_path() -> None:
    adapter = build_runtime_adapter(
        ProviderRuntimeOptions(
            protocol="openai-chat-completions",
            model="test-model",
            base_url="https://example.test/v1",
        )
    )

    provider = cast(OpenAIChatCompletionsProvider, adapter.provider)
    assert provider.api_path == "/chat/completions"


@pytest.mark.asyncio
async def test_ad_hoc_openai_chat_completions_respects_custom_api_path() -> None:
    adapter = build_runtime_adapter(
        ProviderRuntimeOptions(
            protocol="openai-chat-completions",
            model="test-model",
            base_url="https://example.test/v1",
            api_path="/custom/path",
        )
    )

    provider = cast(OpenAIChatCompletionsProvider, adapter.provider)
    assert provider.api_path == "/custom/path"


def test_factory_builds_anthropic_messages_adapter_from_protocol_registry() -> None:
    adapter = build_runtime_adapter(
        ProviderRuntimeOptions(
            protocol="anthropic-messages",
            provider_id="anthropic",
            model="claude-test",
            base_url="https://api.example.test/",
        )
    )

    provider = cast(AnthropicMessagesProvider, adapter.provider)
    assert provider.provider_id == "anthropic"
    assert provider.base_url == "https://api.example.test"
    assert provider.api_path == "/v1/messages"

from __future__ import annotations

import json

import httpx
import pytest

from ouro.config import ProviderConfigManager, ProviderRuntimeOptions
from ouro.config.provider_templates import get_provider_template
from ouro.kernel.reasoning import ReasoningRequest
from ouro.providers import build_runtime_adapter
from ouro.providers.http_transport import HttpxProviderHTTPTransport
from ouro.serialization.messages import ModelMessage
from ouro.serialization.provider import ProviderContext
from tests.providers.responses_fixtures import message, terminal


@pytest.mark.parametrize(
    "model_id",
    [endpoint.model_id for endpoint in get_provider_template("openai").endpoints],
)
async def test_openai_preset_sends_native_responses_tools_and_reasoning(
    tmp_path, monkeypatch, model_id
):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    manager = ProviderConfigManager(tmp_path)
    provider = manager.create_from_template(
        get_provider_template("openai"), api_key_env="OPENAI_API_KEY"
    )
    endpoint = next(item for item in provider.endpoints if item.model_id == model_id)
    requests = []

    def respond(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["authorization"] == "Bearer fixture-key"
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(terminal([message()]))}\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(
            "ouro.providers.http_provider.HttpxProviderHTTPTransport",
            lambda: HttpxProviderHTTPTransport(client),
        )
        adapter = build_runtime_adapter(
            manager.resolve_runtime_options(
                ProviderRuntimeOptions(
                    provider_id=provider.provider_id,
                    endpoint_id=endpoint.endpoint_id,
                    reasoning_request=ReasoningRequest(mode="enabled", effort="high"),
                )
            )
        )
        try:
            events = [
                event
                async for event in adapter.stream(
                    ProviderContext(
                        system_prompt="Answer briefly.",
                        messages=[ModelMessage.text(role="user", text="Reply OK.")],
                        tools=[
                            dict(
                                name="echo",
                                description="Return the given value",
                                parameters_schema={"type": "object", "properties": {}},
                            )
                        ],
                    )
                )
            ]
        finally:
            await adapter.provider.close()
    assert events[-1].type == "done"
    assert not any(event.type == "error" for event in events)
    assert len(requests) == 1
    payload = requests[0]
    assert payload["model"] == model_id
    if endpoint.system_prompt_message_role == "developer":
        assert "instructions" not in payload
        assert payload["input"][0] == {
            "type": "message",
            "role": "developer",
            "content": "Answer briefly.",
        }
    else:
        assert payload["instructions"] == "Answer briefly."
    assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert payload["tools"][0]["name"] == "echo"
    assert "max_output_tokens" not in payload
    assert payload["store"] is False
    assert "reasoning.encrypted_content" in payload["include"]
    assert (
        not {"messages", "reasoning_effort", "max_tokens", "temperature", "top_p"} & payload.keys()
    )

"""Responses wire adapter, independent of subscription products and OAuth drivers."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from copy import deepcopy
from typing import Any

from ouro.auth.request_auth import RequestAuthenticator
from ouro.config.endpoints import SystemPromptMessageRole
from ouro.config.provider_headers import ProviderHeaderValue
from ouro.config.provider_models import (
    OPENAI_RESPONSES_API_PATH,
    validate_request_options,
    validate_responses_reasoning_profile,
)
from ouro.core.messages import ModelMessage
from ouro.core.provider import (
    ModelMetadata,
    ProviderCheckResult,
    ProviderRetryPolicy,
    ProviderStreamEvent,
)
from ouro.core.request_context import ProviderRequestContext
from ouro.providers.authentication import ProviderRequestPolicy, request_authentication
from ouro.providers.connection_check import check_connection_events
from ouro.providers.http_provider import HTTPModelProvider
from ouro.providers.http_transport import ProviderHTTPTransport
from ouro.providers.openai_responses.codec import responses_input, responses_tools
from ouro.providers.openai_responses.errors import OpenAIResponsesError
from ouro.providers.openai_responses.stream import responses_events
from ouro.providers.reasoning import ReasoningPayloadEncoder
from ouro.providers.request_context import model_request_context


class OpenAIResponsesProvider(HTTPModelProvider):
    provider_id = "openai-responses"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        authenticator: RequestAuthenticator | None = None,
        request_policy: ProviderRequestPolicy | None = None,
        provider_id: str | None = None,
        api_path: str = OPENAI_RESPONSES_API_PATH,
        timeout: float = 60,
        transport: ProviderHTTPTransport | None = None,
        default_headers: Mapping[str, str] | None = None,
        headers: Mapping[str, ProviderHeaderValue] | None = None,
        request_options: Mapping[str, Any] | None = None,
        system_prompt_message_role: SystemPromptMessageRole | None = None,
        reasoning_encoder: ReasoningPayloadEncoder | None = None,
        retry_policy: ProviderRetryPolicy | None = None,
    ) -> None:
        self.authenticator = self._request_authenticator(api_key, authenticator)
        self.request_policy = request_policy or ProviderRequestPolicy()
        super().__init__(
            base_url=base_url,
            api_path=api_path,
            provider_id=provider_id,
            timeout=timeout,
            transport=transport,
            default_headers=default_headers,
            headers=headers,
            retry_policy=retry_policy,
        )
        self.request_options = deepcopy(dict(request_options or {}))
        self.reasoning_encoder = reasoning_encoder or ReasoningPayloadEncoder(None)
        self.system_prompt_message_role = system_prompt_message_role

    async def _stream_once(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
        headers: Mapping[str, str],
    ) -> AsyncGenerator[ProviderStreamEvent]:
        payload = self._payload(model, tools)
        url = self.base_url + self.api_path
        async with request_authentication(
            self.authenticator,
            url=url,
            headers=headers,
            policy=self.request_policy,
            redact_errors=self.redact_errors,
        ) as snapshot:
            try:
                payload.update(
                    responses_input(
                        messages,
                        system_prompt=system_prompt,
                        provider_id=self.provider_id,
                        model_id=model.model_id,
                        scope=snapshot.scope,
                        supports_inline_system_messages=model.supports_inline_system_messages,
                        supports_image_input=model.supports_image_input,
                        system_prompt_message_role=self.system_prompt_message_role,
                    )
                )
                chunks = self._chunks(url, snapshot.headers, payload, model.supports_streaming)
                events = responses_events(
                    chunks,
                    provider_id=self.provider_id,
                    model_id=model.model_id,
                    scope=snapshot.scope,
                )
                async with aclosing(events):
                    async for event in events:
                        if event.type == "tool_call_delta" and not model.supports_tools:
                            raise OpenAIResponsesError("unsupported_output_item")
                        yield event
            except OpenAIResponsesError as error:
                yield ProviderStreamEvent(type="error", error=str(error), error_code=error.code)

    async def _chunks(
        self, url: str, headers: Mapping[str, str], payload: dict[str, Any], streaming: bool
    ) -> AsyncGenerator[dict[str, Any]]:
        if streaming:
            stream_json = getattr(self.transport, "stream_json", None)
            if not callable(stream_json):
                raise ValueError("Responses streaming requires an SSE transport")
            async with aclosing(
                stream_json(url=url, headers=headers, payload=payload, timeout=self.timeout)
            ) as chunks:
                async for chunk in chunks:
                    yield chunk
        else:
            response = await self.transport.post_json(
                url=url, headers=headers, payload=payload, timeout=self.timeout
            )
            status = response.get("status")
            kind = (
                {
                    "completed": "response.completed",
                    "incomplete": "response.incomplete",
                    "failed": "response.failed",
                }.get(status)
                if isinstance(status, str)
                else None
            )
            if kind is None:
                raise OpenAIResponsesError("invalid_terminal")
            yield {"type": kind, "response": response}

    def _payload(self, model: ModelMetadata, tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        validate_request_options(
            "openai-responses",
            self.request_options,
            supports_structured_output=model.supports_structured_output,
        )
        if tools and not model.supports_tools:
            raise ValueError("endpoint does not support tools")
        profile = self.reasoning_encoder.profile
        if profile is not None:
            validate_responses_reasoning_profile(profile)
        payload = deepcopy(self.request_options)
        self.reasoning_encoder.apply(payload, model)
        payload.update(
            {
                "model": model.model_id,
                "stream": model.supports_streaming,
                "store": False,
                "include": ["reasoning.encrypted_content"],
            }
        )
        if self.request_policy.supports_output_limit and model.max_output_tokens is not None:
            payload["max_output_tokens"] = model.max_output_tokens
        # Some Responses services reject explicit truncation even at its default value.
        if model.temperature is not None:
            payload["temperature"] = model.temperature
        if tools:
            payload["tools"] = responses_tools(tools)
        return payload

    async def check_connection(
        self, model: ModelMetadata, *, request_context: ProviderRequestContext | None = None
    ) -> ProviderCheckResult:
        request_context = model_request_context(model, request_context, purpose="connection_check")
        return await check_connection_events(
            self.stream(
                model=model,
                messages=[ModelMessage.text(role="user", text="Reply OK.")],
                request_context=request_context,
            ),
            provider_id=self.provider_id,
            model=model,
        )

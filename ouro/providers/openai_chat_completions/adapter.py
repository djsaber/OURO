from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from typing import Any, Literal

from ouro.auth.request_auth import RequestAuthenticator
from ouro.config.provider_headers import ProviderHeaderValue
from ouro.config.provider_models import OPENAI_CHAT_COMPLETIONS_API_PATH
from ouro.core.messages import ModelMessage, ProviderContinuationArtifact
from ouro.core.provider import (
    ModelMetadata,
    ProviderCompletion,
    ProviderFinishReason,
    ProviderRetryPolicy,
    ProviderStreamEvent,
)
from ouro.providers.authentication import ProviderRequestPolicy
from ouro.providers.chat_messages import ChatMessageProvider
from ouro.providers.http_transport import ProviderHTTPTransport
from ouro.providers.openai_chat_completions.codec import (
    ChatCompletionUsage,
    _content_to_text,
    _error_from_response,
    _first_choice,
    _tool_call_deltas,
    _tool_to_chat_completions,
    copy_reasoning_arrays,
    messages_to_chat_completions,
    reasoning_continuation,
    reasoning_text_from_response,
)
from ouro.providers.reasoning import ReasoningPayloadEncoder


class OpenAIChatCompletionsProvider(ChatMessageProvider):
    provider_id = "openai-chat-completions"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        authenticator: RequestAuthenticator | None = None,
        request_policy: ProviderRequestPolicy | None = None,
        provider_id: str | None = None,
        api_path: str = OPENAI_CHAT_COMPLETIONS_API_PATH,
        timeout: float = 60.0,
        transport: ProviderHTTPTransport | None = None,
        default_headers: Mapping[str, str] | None = None,
        headers: Mapping[str, ProviderHeaderValue] | None = None,
        request_options: Mapping[str, Any] | None = None,
        reasoning_encoder: ReasoningPayloadEncoder | None = None,
        reasoning_text_field: Literal["reasoning_content", "reasoning"] | None = None,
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
        self.request_options = dict(request_options or {})
        self.reasoning_encoder = reasoning_encoder or ReasoningPayloadEncoder(None)
        self.api_key = api_key
        self.reasoning_text_field = reasoning_text_field

    def _message_payload(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        converted_messages = messages_to_chat_completions(
            messages,
            system_prompt=system_prompt,
            supports_inline_system_messages=model.supports_inline_system_messages,
            supports_image_input=model.supports_image_input,
            supports_audio_input=model.supports_audio_input,
            supports_video_input=model.supports_video_input,
            provider_id=self.provider_id,
            model_id=model.model_id,
            reasoning_text_field=self.reasoning_text_field,
        )
        payload: dict[str, Any] = dict(self.request_options)
        if "response_format" in payload and not model.supports_structured_output:
            raise ValueError("response_format requires an endpoint with structured output support")
        payload["model"] = model.model_id
        payload["messages"] = converted_messages
        if model.temperature is not None:
            payload["temperature"] = model.temperature
        else:
            payload.pop("temperature", None)
        if self.request_policy.supports_output_limit and model.max_output_tokens is not None:
            payload["max_tokens"] = model.max_output_tokens
        else:
            payload.pop("max_tokens", None)
        self.reasoning_encoder.apply(payload, model)
        if tools and model.supports_tools:
            payload["tools"] = [_tool_to_chat_completions(tool) for tool in tools]
        else:
            payload.pop("tools", None)
        return payload

    async def _events_from_response(
        self,
        response: Mapping[str, Any],
        *,
        model: ModelMetadata,
        supports_tools: bool,
    ) -> AsyncGenerator[ProviderStreamEvent]:
        response_error = _error_from_response(response)
        if response_error:
            yield ProviderStreamEvent(type="error", error=response_error)
            return

        usage = ChatCompletionUsage()
        usage.update(response.get("usage"))
        choice = _first_choice(response)
        if choice is None:
            yield ProviderStreamEvent(type="error", error="provider response has no choices")
            return

        message = choice.get("message") or {}
        if not isinstance(message, Mapping):
            yield ProviderStreamEvent(type="error", error="provider response message is invalid")
            return

        continuation = reasoning_continuation(copy_reasoning_arrays(message))
        reasoning = reasoning_text_from_response(message)
        has_reasoning = bool(reasoning or continuation)
        if reasoning:
            yield ProviderStreamEvent(type="reasoning_delta", reasoning_content=reasoning)

        content = _content_to_text(message.get("content"))
        if content:
            yield ProviderStreamEvent(type="text_delta", text=content)
        refusal = _content_to_text(message.get("refusal"))
        if refusal:
            yield ProviderStreamEvent(type="text_delta", text=refusal)

        tool_calls = _tool_call_deltas(message)
        if tool_calls and not supports_tools:
            yield ProviderStreamEvent(
                type="error",
                error="provider returned tool calls for an endpoint without tool support",
            )
            return
        for tool_call in tool_calls:
            yield ProviderStreamEvent(type="tool_call_delta", tool_call_delta=tool_call)
        if continuation:
            yield ProviderStreamEvent(
                type="continuation",
                continuation=ProviderContinuationArtifact(
                    provider_id=self.provider_id,
                    protocol="openai-chat-completions",
                    model_id=model.model_id,
                    blocks=(continuation,),
                ),
            )
        yield ProviderStreamEvent(
            type="done",
            usage=usage.finish(),
            completion=_chat_completions_completion(
                choice.get("finish_reason"), has_reasoning=has_reasoning, refused=bool(refusal)
            ),
        )

    async def _events_from_stream(
        self,
        chunks: AsyncIterator[Mapping[str, Any]],
        *,
        model: ModelMetadata,
        supports_tools: bool,
    ) -> AsyncGenerator[ProviderStreamEvent]:
        usage = ChatCompletionUsage()
        saw_reasoning = False
        saw_refusal = False
        continuation_reasoning: dict[str, list[Any]] = {}
        provider_finish_reason: str | None = None

        async for chunk in chunks:
            response_error = _error_from_response(chunk)
            if response_error:
                yield ProviderStreamEvent(type="error", error=response_error)
                return

            choice = _first_choice(chunk)
            usage.update_chunk(chunk, choice)
            if choice is None:
                continue
            chunk_finish_reason = choice.get("finish_reason")
            if isinstance(chunk_finish_reason, str) and chunk_finish_reason:
                provider_finish_reason = chunk_finish_reason
            delta = choice.get("delta") or {}
            if not isinstance(delta, Mapping):
                continue

            fields = copy_reasoning_arrays(delta)
            reasoning = reasoning_text_from_response(delta)
            saw_reasoning = saw_reasoning or bool(reasoning)
            for field, value in fields.items():
                continuation_reasoning.setdefault(field, []).extend(value)
            if reasoning:
                yield ProviderStreamEvent(type="reasoning_delta", reasoning_content=reasoning)

            content = _content_to_text(delta.get("content"))
            if content:
                yield ProviderStreamEvent(type="text_delta", text=content)
            refusal = _content_to_text(delta.get("refusal"))
            if refusal:
                saw_refusal = True
                yield ProviderStreamEvent(type="text_delta", text=refusal)

            for tool_call_delta in _tool_call_deltas(delta):
                if not supports_tools:
                    yield ProviderStreamEvent(
                        type="error",
                        error="provider returned tool calls for an endpoint without tool support",
                    )
                    return
                yield ProviderStreamEvent(
                    type="tool_call_delta",
                    tool_call_delta=tool_call_delta,
                )

        if provider_finish_reason is None:
            yield ProviderStreamEvent(
                type="error",
                error="provider stream ended without finish_reason",
            )
            return

        continuation = reasoning_continuation(continuation_reasoning)
        if continuation:
            yield ProviderStreamEvent(
                type="continuation",
                continuation=ProviderContinuationArtifact(
                    provider_id=self.provider_id,
                    protocol="openai-chat-completions",
                    model_id=model.model_id,
                    blocks=(continuation,),
                ),
            )
        yield ProviderStreamEvent(
            type="done",
            usage=usage.finish(),
            completion=_chat_completions_completion(
                provider_finish_reason,
                has_reasoning=saw_reasoning or bool(continuation),
                refused=saw_refusal,
            ),
        )


def _chat_completions_completion(
    value: object, *, has_reasoning: bool = False, refused: bool = False
) -> ProviderCompletion:
    provider_reason = value if isinstance(value, str) and value else None
    mapping: dict[str, ProviderFinishReason] = {
        "stop": "stop",
        "length": "length",
        "tool_calls": "tool_call",
        "function_call": "tool_call",
        "content_filter": "content_filter",
    }
    finish_reason = (
        mapping.get(provider_reason, "other") if provider_reason is not None else "unknown"
    )
    return ProviderCompletion(
        finish_reason="content_filter" if refused else finish_reason,
        provider_finish_reason=provider_reason,
        has_reasoning=has_reasoning,
    )

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from copy import deepcopy
from typing import Any

from ouro.auth.request_auth import RequestAuthenticator
from ouro.config.provider_headers import ProviderHeaderValue
from ouro.config.provider_models import ANTHROPIC_MESSAGES_API_PATH
from ouro.core.messages import ModelMessage, ProviderContinuationArtifact
from ouro.core.provider import (
    ModelMetadata,
    ProviderCompletion,
    ProviderFinishReason,
    ProviderRetryPolicy,
    ProviderStreamEvent,
    ToolCallDelta,
)
from ouro.core.tools import parse_tool_arguments
from ouro.providers.anthropic_messages.codec import (
    content_blocks_from_response,
    continuation_blocks_from_response,
    error_from_anthropic,
    merge_usage,
    messages_to_anthropic_messages,
    tool_to_anthropic_messages,
    tool_use_delta,
    usage_from_anthropic,
)
from ouro.providers.authentication import ProviderRequestPolicy
from ouro.providers.chat_messages import ChatMessageProvider
from ouro.providers.http_transport import ProviderHTTPTransport
from ouro.providers.reasoning import ReasoningPayloadEncoder


class AnthropicMessagesProvider(ChatMessageProvider):
    """Adapter for Anthropic's Messages wire protocol and compatible gateways."""

    provider_id = "anthropic-messages"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        authenticator: RequestAuthenticator | None = None,
        request_policy: ProviderRequestPolicy | None = None,
        provider_id: str | None = None,
        api_path: str = ANTHROPIC_MESSAGES_API_PATH,
        timeout: float = 60.0,
        transport: ProviderHTTPTransport | None = None,
        default_headers: Mapping[str, str] | None = None,
        headers: Mapping[str, ProviderHeaderValue] | None = None,
        request_options: Mapping[str, Any] | None = None,
        reasoning_encoder: ReasoningPayloadEncoder | None = None,
        retry_policy: ProviderRetryPolicy | None = None,
    ) -> None:
        self.authenticator = self._request_authenticator(api_key, authenticator)
        self.request_policy = request_policy or ProviderRequestPolicy()
        if not self.request_policy.supports_output_limit:
            raise ValueError("Messages protocol requires a request output limit")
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

    def _api_key_headers(self, api_key: str) -> dict[str, str]:
        return {"x-api-key": api_key}

    def _message_payload(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        if model.max_output_tokens is None:
            raise ValueError("Messages protocol requires an explicit max_output_tokens")
        system, converted_messages = messages_to_anthropic_messages(
            messages,
            system_prompt=system_prompt,
            supports_inline_system_messages=model.supports_inline_system_messages,
            supports_image_input=model.supports_image_input,
            provider_id=self.provider_id,
            model_id=model.model_id,
        )
        payload: dict[str, Any] = dict(self.request_options)
        payload.update(
            {
                "model": model.model_id,
                "messages": converted_messages,
                "max_tokens": model.max_output_tokens,
            }
        )
        if system:
            payload["system"] = system
        else:
            payload.pop("system", None)
        if model.temperature is not None:
            payload["temperature"] = model.temperature
        else:
            payload.pop("temperature", None)
        self.reasoning_encoder.apply(payload, model)
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and "display" in thinking:
            if thinking.get("type") not in {"adaptive", "enabled"}:
                raise ValueError("summary requests require an enabled Messages thinking profile")
        if tools and model.supports_tools:
            payload["tools"] = [tool_to_anthropic_messages(tool) for tool in tools]
        else:
            payload.pop("tools", None)
        return payload

    def _headers(self) -> dict[str, str]:
        return {"anthropic-version": "2023-06-01", **self.default_headers}

    async def _events_from_response(
        self,
        response: Mapping[str, Any],
        *,
        model: ModelMetadata,
        supports_tools: bool,
    ) -> AsyncGenerator[ProviderStreamEvent]:
        response_error = error_from_anthropic(response)
        if response_error:
            yield ProviderStreamEvent(type="error", error=response_error)
            return

        text_parts, reasoning_parts, tool_calls = content_blocks_from_response(response)
        if tool_calls and not supports_tools:
            yield ProviderStreamEvent(
                type="error",
                error="provider returned tool calls for an endpoint without tool support",
            )
            return
        for reasoning in reasoning_parts:
            yield ProviderStreamEvent(type="reasoning_delta", reasoning_content=reasoning)
        for text in text_parts:
            yield ProviderStreamEvent(type="text_delta", text=text)
        for tool_call in tool_calls:
            yield ProviderStreamEvent(type="tool_call_delta", tool_call_delta=tool_call)
        continuation_blocks = continuation_blocks_from_response(response)
        if continuation_blocks:
            yield ProviderStreamEvent(
                type="continuation",
                continuation=ProviderContinuationArtifact(
                    provider_id=self.provider_id,
                    protocol="anthropic-messages",
                    model_id=model.model_id,
                    blocks=continuation_blocks,
                ),
            )
        yield ProviderStreamEvent(
            type="done",
            usage=usage_from_anthropic(response.get("usage")),
            completion=_anthropic_messages_completion(
                response.get("stop_reason"),
                has_reasoning=any(
                    block.get("type") in {"thinking", "redacted_thinking"}
                    for block in (response.get("content") or [])
                    if isinstance(block, Mapping)
                ),
            ),
        )

    async def _events_from_stream(
        self,
        chunks: AsyncIterator[Mapping[str, Any]],
        *,
        model: ModelMetadata,
        supports_tools: bool,
    ) -> AsyncGenerator[ProviderStreamEvent]:
        usage: dict[str, Any] = {}
        saw_reasoning = False
        continuation_blocks: dict[int, dict[str, Any]] = {}
        content_fragments: dict[tuple[int, str], list[str]] = {}
        tool_inputs: dict[int, list[str]] = {}
        tool_call_indices: dict[int, int] = {}
        provider_finish_reason: str | None = None
        async for chunk in chunks:
            response_error = error_from_anthropic(chunk)
            if response_error:
                yield ProviderStreamEvent(type="error", error=response_error)
                return

            event_type = chunk.get("type")
            if event_type == "message_start":
                message = chunk.get("message")
                if isinstance(message, Mapping):
                    merge_usage(usage, message.get("usage"))
            elif event_type == "content_block_start":
                block = chunk.get("content_block")
                index = chunk.get("index")
                if not isinstance(block, Mapping) or not isinstance(index, int):
                    continue
                continuation_blocks[index] = deepcopy(dict(block))
                if block.get("type") == "tool_use":
                    if not supports_tools:
                        yield ProviderStreamEvent(
                            type="error",
                            error=(
                                "provider returned tool calls for an endpoint without tool support"
                            ),
                        )
                        return
                    tool_call_index = tool_call_indices.setdefault(index, len(tool_call_indices))
                    yield ProviderStreamEvent(
                        type="tool_call_delta",
                        tool_call_delta=tool_use_delta(block, tool_call_index, streaming=True),
                    )
                elif block.get("type") in {"thinking", "redacted_thinking"}:
                    saw_reasoning = True
            elif event_type == "content_block_delta":
                delta = chunk.get("delta")
                index = chunk.get("index")
                if not isinstance(delta, Mapping):
                    continue
                delta_type = delta.get("type")
                if delta_type == "text_delta" and isinstance(delta.get("text"), str):
                    text = str(delta["text"])
                    if text:
                        yield ProviderStreamEvent(type="text_delta", text=text)
                    if isinstance(index, int) and index in continuation_blocks:
                        content_fragments.setdefault((index, "text"), []).append(text)
                elif delta_type == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    thinking = str(delta["thinking"])
                    if thinking:
                        saw_reasoning = True
                        yield ProviderStreamEvent(
                            type="reasoning_delta",
                            reasoning_content=thinking,
                        )
                    if isinstance(index, int) and index in continuation_blocks:
                        content_fragments.setdefault((index, "thinking"), []).append(thinking)
                elif delta_type == "signature_delta" and isinstance(delta.get("signature"), str):
                    if isinstance(index, int) and index in continuation_blocks:
                        content_fragments.setdefault((index, "signature"), []).append(
                            str(delta["signature"])
                        )
                elif delta_type == "input_json_delta" and isinstance(
                    delta.get("partial_json"), str
                ):
                    if not isinstance(index, int) or index not in tool_call_indices:
                        yield ProviderStreamEvent(
                            type="error",
                            error=(
                                "provider streamed tool input for an unknown content block "
                                f"index: {index!r}"
                            ),
                        )
                        return
                    partial_json = str(delta["partial_json"])
                    if partial_json and index in continuation_blocks:
                        tool_inputs.setdefault(index, []).append(partial_json)
                    yield ProviderStreamEvent(
                        type="tool_call_delta",
                        tool_call_delta=ToolCallDelta(
                            index=tool_call_indices[index],
                            arguments_delta=partial_json,
                        ),
                    )
                elif delta_type == "citations_delta" and isinstance(delta.get("citation"), Mapping):
                    if isinstance(index, int) and index in continuation_blocks:
                        continuation_blocks[index].setdefault("citations", []).append(
                            deepcopy(dict(delta["citation"]))
                        )
            elif event_type == "message_delta":
                merge_usage(usage, chunk.get("usage"))
                delta = chunk.get("delta")
                if isinstance(delta, Mapping):
                    stop_reason = delta.get("stop_reason")
                    if isinstance(stop_reason, str) and stop_reason:
                        provider_finish_reason = stop_reason
            elif event_type == "message_stop":
                completion = _anthropic_messages_completion(
                    provider_finish_reason, has_reasoning=saw_reasoning
                )
                if continuation_blocks and completion.finish_reason in {
                    "stop",
                    "tool_call",
                    "unknown",
                }:
                    for (index, field), fragments in content_fragments.items():
                        initial = str(continuation_blocks[index].get(field) or "")
                        continuation_blocks[index][field] = initial + "".join(fragments)
                    try:
                        for index, fragments in tool_inputs.items():
                            continuation_blocks[index]["input"] = parse_tool_arguments(
                                "".join(fragments)
                            )
                    except ValueError, RecursionError:
                        pass
                    else:
                        yield ProviderStreamEvent(
                            type="continuation",
                            continuation=ProviderContinuationArtifact(
                                provider_id=self.provider_id,
                                protocol="anthropic-messages",
                                model_id=model.model_id,
                                blocks=(
                                    {
                                        "content": [
                                            continuation_blocks[i]
                                            for i in sorted(continuation_blocks)
                                        ]
                                    },
                                ),
                            ),
                        )
                yield ProviderStreamEvent(
                    type="done",
                    usage=usage_from_anthropic(usage),
                    completion=completion,
                )
                return

        yield ProviderStreamEvent(
            type="error",
            error="provider stream ended without message_stop",
        )


def _anthropic_messages_completion(
    value: object, *, has_reasoning: bool = False
) -> ProviderCompletion:
    provider_reason = value if isinstance(value, str) and value else None
    mapping: dict[str, ProviderFinishReason] = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_call",
        "refusal": "content_filter",
    }
    finish_reason = (
        mapping.get(provider_reason, "other") if provider_reason is not None else "unknown"
    )
    return ProviderCompletion(
        finish_reason=finish_reason,
        provider_finish_reason=provider_reason,
        has_reasoning=has_reasoning,
    )

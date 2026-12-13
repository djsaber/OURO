from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from ouro.kernel.content import MediaModality, input_modalities
from ouro.kernel.context import ContextBudget
from ouro.kernel.reasoning import (
    ReasoningCapability,
    ReasoningRequest,
    ReasoningResolution,
    resolve_reasoning,
)
from ouro.kernel.request_context import ProviderRequestContext
from ouro.kernel.usage import BillingMode
from ouro.serialization import Metadata, MetadataField, OuroModel
from ouro.serialization.messages import ModelMessage, ProviderContinuationArtifact, ToolCallRequest

ProviderFinishReason = Literal[
    "stop",
    "length",
    "tool_call",
    "content_filter",
    "other",
    "unknown",
]


class ModelMetadata(OuroModel):
    model_id: str
    provider_id: str
    endpoint_id: str | None = None
    display_name: str | None = None
    context_window: int = Field(default=128_000, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1, strict=True)
    temperature: float | None = None
    supports_tools: bool = True
    supports_image_input: bool = False
    supports_audio_input: bool = False
    supports_video_input: bool = False
    supports_inline_system_messages: bool = False
    supports_streaming: bool = True
    supports_structured_output: bool = False
    reasoning: ReasoningCapability = Field(default_factory=ReasoningCapability)
    reasoning_request: ReasoningRequest = Field(default_factory=ReasoningRequest)
    billing_mode: BillingMode = "unknown"
    metadata: Metadata = MetadataField

    @model_validator(mode="after")
    def _validate_token_limits(self) -> ModelMetadata:
        ContextBudget(context_window=self.context_window, max_output_tokens=self.max_output_tokens)
        resolve_reasoning(self.reasoning, self.reasoning_request)
        return self

    @property
    def context_budget(self) -> ContextBudget:
        return ContextBudget(
            context_window=self.context_window, max_output_tokens=self.max_output_tokens
        )

    @property
    def input_modalities(self) -> frozenset[MediaModality]:
        return input_modalities(
            supports_image_input=self.supports_image_input,
            supports_audio_input=self.supports_audio_input,
            supports_video_input=self.supports_video_input,
        )

    @property
    def reasoning_resolution(self) -> ReasoningResolution:
        return resolve_reasoning(self.reasoning, self.reasoning_request)


class Usage(OuroModel):
    """Canonical token usage decoded from a provider response.

    This type must never be populated from OURO's context-size estimator.
    ``input_tokens`` always includes cached input; cache read/write fields are
    informational subsets of that total regardless of the provider wire protocol.
    ``estimated_cost``, when supplied by an adapter, is denominated in USD.
    """

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    estimated_cost: float | None = Field(default=None, ge=0)


class ProviderRetryNotice(OuroModel):
    attempt: int = Field(ge=2)
    max_attempts: int = Field(ge=2)
    delay_seconds: float = Field(ge=0)
    reason: str


class ProviderCheckResult(OuroModel):
    provider_id: str
    ok: bool
    model_id: str | None = None
    message: str = ""
    error_code: str | None = None
    metadata: Metadata = MetadataField


class ProviderCompletion(OuroModel):
    """Terminal response facts, independent of whether the agent can use the output."""

    finish_reason: ProviderFinishReason = "unknown"
    provider_finish_reason: str | None = None
    has_reasoning: bool = False


class ToolCallDelta(OuroModel):
    """Provider-neutral fragment of one streamed tool call.

    ``index`` is the zero-based ordinal among tool calls in the assistant
    response. Provider-native content-block coordinates must be normalized by
    the adapter before crossing this boundary. ``arguments_delta`` is None
    when this fragment supplies no argument text. Every string, including
    the empty string, contributes literal text to the call's arguments.
    """

    index: int = Field(ge=0)
    id_delta: str = ""
    name_delta: str = ""
    arguments_delta: str | None = None


class ProviderStreamEvent(OuroModel):
    type: Literal[
        "text_delta",
        "reasoning_delta",
        "continuation",
        "tool_call_delta",
        "retry_scheduled",
        "done",
        "error",
    ]
    text: str | None = None
    reasoning_content: str | None = None
    continuation: ProviderContinuationArtifact | None = None
    tool_call_delta: ToolCallDelta | None = None
    usage: Usage | None = None
    completion: ProviderCompletion | None = None
    retry: ProviderRetryNotice | None = None
    error: str | None = None
    error_code: str | None = None

    @classmethod
    def from_tool_call(
        cls,
        tool_call: ToolCallRequest | dict[str, Any],
        *,
        index: int | None = None,
    ) -> ProviderStreamEvent:
        """Normalize one complete provider response call into the delta-only stream."""

        call = ToolCallRequest.model_validate(tool_call)
        return cls(
            type="tool_call_delta",
            tool_call_delta=ToolCallDelta(
                index=call.source_index if index is None else index,
                id_delta=call.id,
                name_delta=call.name,
                arguments_delta=json.dumps(
                    call.arguments,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )

    @model_validator(mode="after")
    def _validate_payload(self) -> ProviderStreamEvent:
        required_payloads = {
            "text_delta": self.text,
            "reasoning_delta": self.reasoning_content,
            "continuation": self.continuation,
            "tool_call_delta": self.tool_call_delta,
            "retry_scheduled": self.retry,
            "error": self.error,
        }
        if self.type in required_payloads and required_payloads[self.type] is None:
            raise ValueError(f"provider stream event {self.type!r} is missing its payload")
        if self.type != "error" and self.error_code is not None:
            raise ValueError("provider error code may only be emitted on an error event")
        if self.type == "done" and any(
            value is not None
            for value in (
                self.text,
                self.reasoning_content,
                self.continuation,
                self.tool_call_delta,
                self.retry,
                self.error,
            )
        ):
            raise ValueError("provider stream done event may only contain usage and completion")
        if self.type != "done" and self.usage is not None:
            raise ValueError("provider usage may only be emitted on a done event")
        if self.type != "done" and self.completion is not None:
            raise ValueError("provider completion may only be emitted on a done event")
        if self.type == "done" and self.completion is None:
            self.completion = ProviderCompletion()
        return self


class Provider(Protocol):
    provider_id: str

    async def check_connection(
        self, model: ModelMetadata, *, request_context: ProviderRequestContext | None = None
    ) -> ProviderCheckResult: ...

    def stream(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str = "",
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None = None,
        request_context: ProviderRequestContext | None = None,
    ) -> AsyncIterator[ProviderStreamEvent]: ...


class ProviderContext(OuroModel):
    """Provider-neutral arguments accepted by OURO's unified Provider boundary."""

    system_prompt: str = ""
    messages: list[ModelMessage] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)


class RuntimeAdapter:
    def __init__(self, provider: Provider, model: ModelMetadata) -> None:
        self.provider = provider
        self.model = model

    def with_reasoning(self, request: ReasoningRequest) -> RuntimeAdapter:
        """Bind provider-neutral reasoning intent without mutating a shared adapter."""

        model = self.model.model_copy(update={"reasoning_request": request})
        _ = model.reasoning_resolution
        return RuntimeAdapter(self.provider, model)

    def with_output_limit(self, max_output_tokens: int | None) -> RuntimeAdapter:
        """Bind this request's output limit without changing the shared adapter."""
        model = ModelMetadata.model_validate(
            {**self.model.model_dump(), "max_output_tokens": max_output_tokens}
        )
        return RuntimeAdapter(self.provider, model)

    def stream(
        self, context: ProviderContext, *, request_context: ProviderRequestContext | None = None
    ) -> AsyncIterator[ProviderStreamEvent]:
        return self.provider.stream(
            model=self.model,
            system_prompt=context.system_prompt,
            messages=context.messages,
            tools=context.tools,
            request_context=request_context,
        )

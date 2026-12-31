from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from ..content import MediaModality, input_modalities
from ..context import ContextBudget, ModelRequestHeader, PreparedRequest
from ..model_completion import ModelCompletionFailure, model_completion_failure
from ..provider_input import (
    ModelMessage,
    ProviderContinuationArtifact,
    ToolCallRequest,
    model_message,
    provider_tool,
)
from ..reasoning import (
    ReasoningCapability,
    ReasoningRequest,
    ReasoningResolution,
    resolve_reasoning,
)
from ..request_context import ProviderRequestContext
from ..run import RunRecord
from ..session import SessionMeta
from ..usage import BillingMode, UsageEntry
from ..values import JsonObject


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_microusd: int | None = None
    billing_mode: BillingMode = "unknown"

    def __post_init__(self) -> None:
        if (
            min(
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
                self.cost_microusd or 0,
            )
            < 0
        ):
            raise ValueError("usage cannot be negative")

    def for_session(
        self,
        header: ModelRequestHeader,
        meta: SessionMeta,
        run: RunRecord,
        purpose: Literal["agent", "compaction"],
        identity: JsonObject,
    ) -> UsageEntry:
        return self._entry(
            header,
            identity,
            purpose=purpose,
            session_id=meta.session_id,
            run_id=run.run_id,
            root_session_id=meta.root_session_id,
            run_kind=run.kind,
            workspace=meta.workspace,
        )

    def for_plugin(
        self,
        header: ModelRequestHeader,
        owner_id: str,
        identity: JsonObject,
    ) -> UsageEntry:
        return self._entry(
            header,
            identity,
            purpose="plugin",
            owner_id=owner_id,
        )

    def _entry(
        self,
        header: ModelRequestHeader,
        identity: JsonObject,
        *,
        purpose: Literal["agent", "compaction", "plugin"],
        session_id: str | None = None,
        run_id: str | None = None,
        root_session_id: str | None = None,
        run_kind: Literal["agent", "compaction"] | None = None,
        owner_id: str | None = None,
        workspace: str | None = None,
    ) -> UsageEntry:
        endpoint = identity["endpoint_id"]
        return UsageEntry(
            header.request_id,
            str(identity["provider_id"] or header.model_route),
            str(identity["model_id"] or header.model_route),
            self.input_tokens,
            self.output_tokens,
            session_id,
            run_id,
            root_session_id,
            purpose=purpose,
            run_kind=run_kind,
            owner_id=owner_id,
            endpoint_id=endpoint if isinstance(endpoint, str) else None,
            workspace=workspace,
            billing_mode=self.billing_mode,
            cost_microusd=self.cost_microusd,
            cache_read_tokens=self.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens,
        )


ProviderFinishReason = Literal[
    "stop",
    "length",
    "tool_call",
    "content_filter",
    "other",
    "unknown",
]


@dataclass(slots=True, frozen=True)
class ModelMetadata:
    model_id: str
    provider_id: str
    endpoint_id: str | None = None
    display_name: str | None = None
    context_window: int = 128_000
    max_output_tokens: int | None = None
    temperature: float | None = None
    supports_tools: bool = True
    supports_image_input: bool = False
    supports_audio_input: bool = False
    supports_video_input: bool = False
    supports_inline_system_messages: bool = False
    supports_streaming: bool = True
    supports_structured_output: bool = False
    reasoning: ReasoningCapability = field(default_factory=ReasoningCapability)
    reasoning_request: ReasoningRequest = field(default_factory=ReasoningRequest)
    billing_mode: BillingMode = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        ContextBudget(context_window=self.context_window, max_output_tokens=self.max_output_tokens)
        resolve_reasoning(self.reasoning, self.reasoning_request)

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


@dataclass(slots=True, frozen=True)
class ProviderRetryNotice:
    attempt: int
    max_attempts: int
    delay_seconds: float
    reason: str


@dataclass(slots=True, frozen=True)
class ProviderCheckResult:
    provider_id: str
    ok: bool
    model_id: str | None = None
    message: str = ""
    error_code: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class ProviderCompletion:
    """Terminal response facts, independent of whether the agent can use the output."""

    provider: str | None = None
    model: str | None = None
    endpoint: str | None = None
    finish_reason: ProviderFinishReason = "unknown"
    provider_finish_reason: str | None = None
    has_reasoning: bool = False


@dataclass(slots=True, frozen=True)
class ToolCallDelta:
    """Provider-neutral fragment of one streamed tool call.

    ``index`` is the zero-based ordinal among tool calls in the assistant
    response. Provider-native content-block coordinates must be normalized by
    the adapter before crossing this boundary. ``arguments_delta`` is None
    when this fragment supplies no argument text. Every string, including
    the empty string, contributes literal text to the call's arguments.
    """

    index: int
    id_delta: str = ""
    name_delta: str = ""
    arguments_delta: str | None = None

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError("invalid tool call index")


@dataclass(slots=True, frozen=True)
class ProviderStreamEvent:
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
    usage: ProviderUsage | None = None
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

        call = ToolCallRequest(**tool_call) if isinstance(tool_call, dict) else tool_call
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

    def __post_init__(self) -> None:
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
            object.__setattr__(self, "completion", ProviderCompletion())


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


class ModelCapabilities:
    __slots__ = ()
    model: ModelMetadata

    @property
    def supports_inline_system_messages(self) -> bool:
        return self.model.supports_inline_system_messages

    @property
    def model_identity(self) -> JsonObject:
        return {
            "provider_id": self.model.provider_id,
            "endpoint_id": self.model.endpoint_id,
            "model_id": self.model.model_id,
        }

    @property
    def context_budget(self) -> ContextBudget:
        return self.model.context_budget

    @property
    def input_modalities(self) -> frozenset[MediaModality]:
        return self.model.input_modalities


@dataclass(frozen=True, slots=True)
class ModelEndpoint(ModelCapabilities):
    provider: Provider
    model: ModelMetadata
    contextual_media: bool = False

    def stream(self, request: PreparedRequest) -> AsyncIterator[ProviderStreamEvent]:
        model = self.model
        header = request.header
        facts = {
            "request.id": header.request_id,
            "model.id": model.model_id,
            "provider.id": model.provider_id,
            "request.purpose": str(header.context.get("purpose", "agent")),
        }
        if isinstance(sid := header.context.get("session_id"), str):
            facts["session.id"] = sid
        if isinstance(rid := header.context.get("run_id"), str):
            facts["run.id"] = rid
        if model.endpoint_id:
            facts["endpoint.id"] = model.endpoint_id
        tools = [provider_tool(t) for t in request.tools]
        messages = [model_message(m) for frame in request.frames for m in frame.messages]
        return self.provider.stream(
            model=model,
            system_prompt=request.system_prompt,
            messages=messages,
            tools=tools,
            request_context=ProviderRequestContext(facts),
        )


def model_identity(
    declared: JsonObject, completion: ProviderCompletion | None = None
) -> JsonObject:
    return {
        f"{key}_id": getattr(completion, key, None) or declared.get(f"{key}_id")
        for key in ("provider", "model", "endpoint")
    }


class ModelProvider(Protocol):
    @property
    def supports_inline_system_messages(self) -> bool: ...
    @property
    def contextual_media(self) -> bool: ...
    @property
    def input_modalities(self) -> frozenset[MediaModality]: ...
    @property
    def model_identity(self) -> JsonObject: ...
    @property
    def context_budget(self) -> ContextBudget | None: ...

    def stream(self, request: PreparedRequest) -> AsyncIterator[ProviderStreamEvent]: ...


type ModelProviderBuilder = Callable[[ModelMetadata, JsonObject], ModelProvider]
type ModelProviderFactory = Callable[[JsonObject], ModelProvider]


@dataclass(frozen=True, slots=True)
class CollectedCompletion:
    """Result of draining a single non-interactive model stream."""

    text: str
    has_reasoning: bool
    has_tool_calls: bool
    completion: ProviderCompletion | None
    usage: ProviderUsage | None = None
    error: str | None = None
    error_code: str | None = None

    @property
    def failure(self) -> ModelCompletionFailure | None:
        if self.error or not self.completion:
            return ModelCompletionFailure(
                self.error_code or "provider_stream_failure",
                self.error or "provider stream ended without a completion event",
            )
        return model_completion_failure(
            self.completion.finish_reason,
            has_text=bool(self.text.strip()),
            has_reasoning=self.has_reasoning or self.completion.has_reasoning,
            has_tool_calls=self.has_tool_calls,
        )

    def check(self) -> tuple[str | None, str | None]:
        failure = self.failure
        if failure and failure.code not in {"model_output_limit", "model_reasoning_only"}:
            return failure.message, self.error_code if not self.completion else failure.code
        return None, None

    def require_text(self, tool_error: str) -> str:
        if self.has_tool_calls and self.completion:
            raise ValueError(tool_error)
        if failure := self.failure:
            raise ValueError(failure.message)
        return self.text


@asynccontextmanager
async def collect_stream(
    chunks: AsyncIterator[ProviderStreamEvent],
    *,
    drain: bool = False,
) -> AsyncGenerator[CollectedCompletion]:
    """Settle any reported usage before closing even a failed response."""
    parts: list[str] = []
    terminal = None
    reasoning = calls = False
    try:
        async for event in chunks:
            if event.type in ("done", "error"):
                terminal = CollectedCompletion(
                    "".join(parts),
                    reasoning,
                    calls,
                    event.completion,
                    event.usage,
                    event.error or "provider stream failed" if event.type == "error" else None,
                    event.error_code,
                )
                if not drain or event.type == "error":
                    break
            if event.type == "text_delta":
                parts.append(event.text or "")
            elif event.type == "reasoning_delta":
                reasoning |= bool(event.reasoning_content)
            elif event.type == "tool_call_delta":
                calls = True
        yield terminal or CollectedCompletion("".join(parts), reasoning, calls, None)
    finally:
        if close := getattr(chunks, "aclose", None):
            await close()

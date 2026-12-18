from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, Protocol

from ..context import ModelRequestHeader, PreparedRequest
from ..run import RunRecord
from ..session import SessionMeta
from ..usage import BillingMode, UsageEntry
from ..values import JsonObject


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_microusd: int | None = None
    billing_mode: BillingMode = "unknown"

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


def model_identity(declared: JsonObject, detail: JsonObject | None = None) -> JsonObject:
    """Scope identity to this request. A completion may report only some fields."""
    reported = detail or {}
    return {
        f"{field}_id": reported.get(field, declared.get(f"{field}_id"))
        for field in ("provider", "endpoint", "model")
    }


@dataclass(frozen=True, slots=True)
class StreamChunk:
    kind: Literal[
        "text_delta",
        "reasoning_delta",
        "continuation",
        "tool_call_delta",
        "retry_scheduled",
        "done",
        "error",
    ]
    text: str = ""
    detail: JsonObject | None = None
    usage: ProviderUsage | None = None


class ModelProvider(Protocol):
    def stream(self, request: PreparedRequest) -> AsyncIterator[StreamChunk]: ...


type ModelProviderFactory = Callable[[JsonObject], ModelProvider]


@dataclass(frozen=True, slots=True)
class CollectedCompletion:
    """Result of draining a single non-interactive model stream."""

    text: str
    has_reasoning: bool
    has_tool_calls: bool
    completed: bool
    detail: JsonObject
    usage: ProviderUsage | None = None
    error: str | None = None
    error_code: str | None = None


async def _drain_stream(chunks: AsyncIterator[StreamChunk]) -> CollectedCompletion:
    parts: list[str] = []
    has_reasoning = False
    has_tool_calls = False
    async for chunk in chunks:
        detail = chunk.detail or {}
        if chunk.kind == "done":
            return CollectedCompletion(
                text="".join(parts),
                has_reasoning=has_reasoning or bool(detail.get("has_reasoning")),
                has_tool_calls=has_tool_calls,
                completed=True,
                detail=detail,
                usage=chunk.usage,
            )
        if chunk.kind == "error":
            code = detail.get("error_code")
            return CollectedCompletion(
                text="".join(parts),
                has_reasoning=has_reasoning,
                has_tool_calls=has_tool_calls,
                completed=False,
                detail=detail,
                error=chunk.text or "provider stream failed",
                error_code=code if isinstance(code, str) else None,
            )
        if chunk.kind == "text_delta":
            parts.append(chunk.text)
        elif chunk.kind == "reasoning_delta":
            has_reasoning |= bool(chunk.text)
        elif chunk.kind == "tool_call_delta":
            has_tool_calls = True
    return CollectedCompletion(
        text="".join(parts),
        has_reasoning=has_reasoning,
        has_tool_calls=has_tool_calls,
        completed=False,
        detail={},
    )


@asynccontextmanager
async def collect_stream(chunks: AsyncIterator[StreamChunk]) -> AsyncGenerator[CollectedCompletion]:
    """Drain a model stream before closing it so callers can settle usage first."""
    try:
        yield await _drain_stream(chunks)
    finally:
        if close := getattr(chunks, "aclose", None):
            await close()

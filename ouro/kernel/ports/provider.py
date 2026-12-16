from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from ..context import ModelRequestHeader, PreparedRequest
from ..run import RunRecord
from ..session import SessionMeta
from ..usage import UsageEntry
from ..values import JsonObject


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_microusd: int | None = None
    billing_mode: Literal["unknown", "usage_based", "subscription"] = "unknown"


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

    def usage_entry(
        self,
        header: ModelRequestHeader,
        meta: SessionMeta,
        run: RunRecord,
        purpose: Literal["agent", "compaction"],
        identity: JsonObject,
    ) -> UsageEntry | None:
        if self.usage is None:
            return None
        endpoint = identity["endpoint_id"]
        return UsageEntry(
            header.request_id,
            str(identity["provider_id"] or header.model_route),
            str(identity["model_id"] or header.model_route),
            self.usage.input_tokens,
            self.usage.output_tokens,
            meta.session_id,
            run.run_id,
            meta.root_session_id,
            purpose=purpose,
            run_kind=run.kind,
            endpoint_id=endpoint if isinstance(endpoint, str) else None,
            workspace=meta.workspace,
            billing_mode=self.usage.billing_mode,
            cost_microusd=self.usage.cost_microusd,
            cache_read_tokens=self.usage.cache_read_tokens,
            cache_write_tokens=self.usage.cache_write_tokens,
        )


class ModelProvider(Protocol):
    def stream(self, request: PreparedRequest) -> AsyncIterator[StreamChunk]: ...


type ModelProviderFactory = Callable[[JsonObject], ModelProvider]

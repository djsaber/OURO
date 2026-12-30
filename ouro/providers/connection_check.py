"""Consume a protocol probe without requiring a full agent answer."""

from collections.abc import AsyncIterator

from ouro.kernel.ports.provider import (
    ModelMetadata,
    ProviderCheckResult,
    ProviderStreamEvent,
    collect_stream,
)


async def check_connection_events(
    events: AsyncIterator[ProviderStreamEvent], *, provider_id: str, model: ModelMetadata
) -> ProviderCheckResult:
    async with collect_stream(events, drain=True) as collected:
        error, error_code = collected.check()
    return ProviderCheckResult(
        provider_id=provider_id,
        model_id=model.model_id,
        ok=not error,
        message=error or "ok",
        error_code=error_code,
        metadata={"endpoint_id": model.endpoint_id} if model.endpoint_id else {},
    )

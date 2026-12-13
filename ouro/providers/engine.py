"""Project a prepared kernel request onto a configured wire provider."""

from collections.abc import AsyncIterator

from ouro.kernel.context import PreparedRequest
from ouro.kernel.ports.provider import ProviderUsage, StreamChunk
from ouro.kernel.provider_input import provider_message, provider_tool
from ouro.kernel.request_context import ProviderRequestContext
from ouro.kernel.values import JsonObject
from ouro.serialization.messages import ModelMessage
from ouro.serialization.provider import ProviderContext, RuntimeAdapter


class EngineProvider:
    def __init__(self, adapter: RuntimeAdapter) -> None:
        self.adapter = adapter
        self.model_identity: JsonObject = {
            "provider_id": adapter.model.provider_id,
            "endpoint_id": adapter.model.endpoint_id,
            "model_id": adapter.model.model_id,
        }
        self.context_budget = adapter.model.context_budget
        self.input_modalities = adapter.model.input_modalities

    async def stream(self, request: PreparedRequest) -> AsyncIterator[StreamChunk]:
        model = self.adapter.model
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
        context = ProviderContext(
            system_prompt=request.system_prompt,
            messages=[
                ModelMessage.model_validate(provider_message(m))
                for frame in request.frames
                for m in frame.messages
            ],
            tools=tools,
        )
        events = self.adapter.stream(context, request_context=ProviderRequestContext(facts))
        try:
            async for event in events:
                detail: JsonObject = {
                    "provider": model.provider_id,
                    "model": model.model_id,
                    "endpoint": model.endpoint_id,
                }
                if event.error_code:
                    detail["error_code"] = event.error_code
                if event.completion:
                    detail["finish_reason"] = event.completion.finish_reason
                    detail["has_reasoning"] = event.completion.has_reasoning
                if event.tool_call_delta:
                    detail = event.tool_call_delta.model_dump(mode="json")
                elif event.continuation:
                    detail = event.continuation.model_dump(mode="json")
                elif event.retry:
                    detail = event.retry.model_dump(mode="json")
                usage = event.usage
                measured = (
                    ProviderUsage(
                        usage.input_tokens,
                        usage.output_tokens,
                        usage.cache_read_tokens,
                        usage.cache_write_tokens,
                        round(usage.estimated_cost * 1_000_000)
                        if usage.estimated_cost is not None
                        else None,
                        model.billing_mode,
                    )
                    if usage
                    else None
                )
                yield StreamChunk(
                    event.type,
                    event.text or event.reasoning_content or event.error or "",
                    detail,
                    measured,
                )
        finally:
            if close := getattr(events, "aclose", None):
                await close()

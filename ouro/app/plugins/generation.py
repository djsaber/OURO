"""Model requests owned by standalone extension commands."""

from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.model_completion import model_completion_failure
from ouro.kernel.ports.extensions import CapabilitySnapshot
from ouro.kernel.ports.storage import UsageLedgerPort
from ouro.kernel.usage import UsageEntry
from ouro.kernel.values import new_id


async def generate(
    catalog: CapabilitySnapshot,
    ledger: UsageLedgerPort,
    owner: str,
    route: str,
    system_prompt: str,
    text: str,
) -> str:
    header = ModelRequestHeader(new_id(), route, {"purpose": "plugin", "owner_id": owner})
    request = PreparedRequest(header, system_prompt, (AtomicFrame((MessageRecord("user", text),)),))
    chunks = catalog.get_provider(route)({}).stream(request)
    output = []
    reasoning = False
    calls = False
    try:
        async for chunk in chunks:
            if chunk.kind == "error":
                raise ValueError(chunk.text)
            if chunk.kind == "text_delta":
                output.append(chunk.text)
            elif chunk.kind == "reasoning_delta":
                reasoning |= bool(chunk.text)
            elif chunk.kind == "tool_call_delta":
                calls = True
            elif chunk.kind == "done":
                detail = chunk.detail or {}
                if usage := chunk.usage:
                    endpoint = detail.get("endpoint")
                    ledger.record_usage(
                        UsageEntry(
                            header.request_id,
                            str(detail.get("provider") or route),
                            str(detail.get("model") or route),
                            usage.input_tokens,
                            usage.output_tokens,
                            purpose="plugin",
                            owner_id=owner,
                            endpoint_id=endpoint if isinstance(endpoint, str) else None,
                            billing_mode=usage.billing_mode,
                            cost_microusd=usage.cost_microusd,
                            cache_read_tokens=usage.cache_read_tokens,
                            cache_write_tokens=usage.cache_write_tokens,
                        )
                    )
                result = "".join(output)
                failure = model_completion_failure(
                    str(detail.get("finish_reason") or "unknown"),
                    has_text=bool(result.strip()),
                    has_reasoning=reasoning,
                    has_tool_calls=calls,
                )
                if failure:
                    raise ValueError(failure.message)
                if calls:
                    raise ValueError("Standalone text generation received tool calls")
                return result
    finally:
        if close := getattr(chunks, "aclose", None):
            await close()
    raise ValueError("Provider stream ended without a completion event")

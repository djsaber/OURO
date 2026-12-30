"""Model requests owned by standalone extension commands."""

from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.ports.extensions import CapabilitySnapshot
from ouro.kernel.ports.provider import collect_stream, model_identity
from ouro.kernel.ports.storage import UsageLedgerPort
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
    provider = catalog.get_provider(route)({})
    selected = model_identity(getattr(provider, "model_identity", {}))
    async with collect_stream(provider.stream(request)) as collected:
        if collected.usage is not None:
            ledger.record_usage(
                collected.usage.for_plugin(
                    header, owner, model_identity(selected, collected.completion)
                )
            )
        return collected.require_text("Standalone text generation received tool calls")

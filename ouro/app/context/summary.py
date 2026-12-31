import re
from dataclasses import dataclass, field, replace

from ouro.app.context.inspection import record_input
from ouro.kernel.context import (
    SUMMARIZATION_PROMPT,
    CompactionPolicy,
    CompactionRecord,
    PreparedRequest,
    RequestSettlement,
)
from ouro.kernel.message import AtomicFrame, MessageRecord, context_frames
from ouro.kernel.ports.extensions import CapabilitySnapshot
from ouro.kernel.ports.provider import collect_stream, model_identity
from ouro.kernel.ports.storage import SessionLedgerPort
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta
from ouro.kernel.values import JsonObject, new_id

from .inspection import projection_options
from .media import MediaProjection


@dataclass(frozen=True)
class CompactionSettings:
    strategy: str = "default"
    fallback: str | None = None
    policy: CompactionPolicy = field(default_factory=CompactionPolicy)
    route: str | None = None
    request_options: JsonObject = field(default_factory=dict)


async def summarize(
    snapshot: CapabilitySnapshot,
    request: PreparedRequest,
    meta: SessionMeta,
    run: RunRecord,
    ledger: SessionLedgerPort,
    history: tuple[MessageRecord, ...],
    settings: CompactionSettings,
    media: MediaProjection,
) -> CompactionRecord:
    header = replace(
        request.header,
        request_id=new_id(),
        model_route=settings.route or request.header.model_route,
        context=request.header.context | {"purpose": "compaction"},
    )
    route = header.model_route
    provider = snapshot.get_provider(route)(
        {"model_route": route, "purpose": "compaction", **settings.request_options}
    )
    boundary = header.context.get("media_elided_through_seq")
    frames = request.frames
    summary_boundary = boundary if isinstance(boundary, int) else 0
    if route != request.header.model_route:
        frames, summary_boundary = media.prepare(
            meta.session_id, provider.input_modalities, context_frames(history), summary_boundary
        )
    header = replace(
        header,
        context=header.context
        | projection_options(provider)
        | {"media_elided_through_seq": summary_boundary},
    )
    selected = model_identity(provider.model_identity)
    instruction = AtomicFrame((MessageRecord("user", SUMMARIZATION_PROMPT),))
    prepared, _, _ = record_input(
        replace(request, header=header, frames=(*frames, instruction), tools=()),
        history,
        provider.context_budget,
    )
    header = prepared.header
    ledger.commit_turn_step(meta.session_id, run, messages=(), request_header=header)
    summary = ""
    usage = None
    try:
        async with collect_stream(provider.stream(prepared)) as collected:
            identity = model_identity(selected, collected.completion)
            usage = (
                collected.usage.for_session(header, meta, run, "compaction", identity)
                if collected.usage is not None
                else None
            )
            text = collected.require_text("summary provider attempted to call a tool")
            match = re.search(r"<summary>(.*?)</summary>", text, re.DOTALL)
            if match is None or not (summary := match.group(1).strip()):
                raise ValueError("summary response did not contain a non-empty <summary> block")
    finally:
        ledger.commit_turn_step(
            meta.session_id,
            run,
            messages=(),
            request_header=RequestSettlement(header.request_id, usage, None, not summary),
        )
    return CompactionRecord(
        meta.session_id,
        run.history_epoch,
        request.frames[-1].messages[-1].message_id,
        summary,
        model_route=route,
    )

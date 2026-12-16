"""Capture the prepared provider input and resolve its immutable history references on demand."""

import base64
import json
from collections.abc import Iterator
from dataclasses import asdict, replace
from typing import Any, cast

from ouro.kernel.context import ContextBudget, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.ports.storage import ContextQueryPort, ResourceStorePort
from ouro.kernel.provider_input import provider_message, provider_order, provider_tool
from ouro.kernel.values import JsonObject

from .history import HistoryPrefix, RunHistory


def _tokens(text: str) -> int:
    ascii_count = len(text) if text.isascii() else len(text.encode("ascii", "ignore"))
    return (ascii_count + 3) // 4 + len(text) - ascii_count


def _protocol_tokens(role: str, calls: list, result: dict | None) -> int:
    protocol = {"role": role, "tool_calls": calls, "tool_result": result}
    return 4 + _tokens(json.dumps(protocol, ensure_ascii=False, sort_keys=True))


_TEXT_OVERHEAD = {
    role: _protocol_tokens(role, [], None)
    for role in ("user", "assistant", "system", "harness", "tool_result")
}


def _estimate(message: dict[str, Any]) -> int:
    role, calls, result = message["role"], message["tool_calls"], message["tool_result"]
    return (
        (_protocol_tokens(role, calls, result) if calls or result else _TEXT_OVERHEAD[role])
        + sum(
            _tokens(block["text"])
            if block["type"] == "text"
            else _tokens(json.dumps(block, ensure_ascii=False))
            if block["type"] == "skill_activation"
            else 2048
            for block in message["content"]
        )
        + max(
            _tokens(message["reasoning_content"]),
            _tokens(json.dumps(message["provider_continuation"], ensure_ascii=False))
            if message["provider_continuation"]
            else 0,
        )
    )


def _message_tokens(message: MessageRecord) -> int:
    """Count ordinary text without constructing a provider payload."""
    content = message.content
    if isinstance(content, list):
        if len(content) != 1 or content[0]["type"] != "text":
            return _estimate(provider_message(message))
        content = cast(str, content[0]["text"])
    if message.continuation:
        return _estimate(provider_message(message))
    return _TEXT_OVERHEAD[message.role] + _tokens(content) + _tokens(message.reasoning_text or "")


def _skeleton(message: dict[str, Any], source: MessageRecord | None) -> dict[str, Any]:
    if source is None:
        return {"literal": message}
    original = provider_message(source)
    blocks: list[int | dict[str, Any]] = []
    for index, (value, before) in enumerate(
        zip(message["content"], original["content"], strict=True)
    ):
        resource_id = before.get("resource_id") or before.get("ref")
        if value == before and not source.meta.get("upload_blocks"):
            blocks.append(index)
        elif resource_id and value.get("type") in {"image", "audio", "video"}:
            blocks.append(
                {
                    "resource_id": resource_id,
                    "media_type": value["media_type"],
                    "type": value["type"],
                    **({"uri_prefix": before["uri_prefix"]} if before.get("uri_prefix") else {}),
                }
            )
        else:
            blocks.append(value)
    return {
        "message_id": source.message_id,
        "content": blocks,
        "role": message["role"],
        "semantic_tag": message["semantic_tag"],
        "semantic_attributes": message["semantic_attributes"],
    }


def record_input(
    request: PreparedRequest,
    history: tuple[MessageRecord, ...],
    budget: ContextBudget | None = None,
    *,
    run_history: RunHistory | None = None,
) -> tuple[PreparedRequest, int, tuple[int, ...]]:
    tools = [provider_tool(t) for t in request.tools]
    fixed = _tokens(request.system_prompt) + sum(
        _tokens(json.dumps(t, ensure_ascii=False, separators=(",", ":"))) for t in tools
    )
    prefix = run_history.prefix if run_history else HistoryPrefix()
    total = fixed + sum(prefix.sizes)
    frame_sizes = list(prefix.sizes)
    offset = len(frame_sizes)
    skeletons = [item.copy() for item in prefix.manifest]
    count = prefix.message_count
    last_seq = history[count - 1].seq if count and "through_message_id" in skeletons[-1] else 0
    pending = history[count:]
    sources = {m.message_id: m for m in pending if m.kind != "summary"}
    # Only an intervening third message can separate a tool call from its receipt.
    if any(len(f.messages) > 2 for f in request.frames[offset:]) and any(
        isinstance(m.content, list) for m in pending
    ):
        request = replace(
            request,
            frames=request.frames[:offset]
            + tuple(
                AtomicFrame(provider_order(f.messages)) if len(f.messages) > 2 else f
                for f in request.frames[offset:]
            ),
        )
    for frame in request.frames[offset:]:
        # Never freeze the open frame, a reordered exchange, or a projection
        # (e.g. an upload whose file may change before the next request).
        if run_history and (
            frame is request.frames[-1]
            or count + len(frame.messages) > len(run_history.messages)
            or any(
                message is not run_history.messages[i]
                for i, message in enumerate(frame.messages, count)
            )
        ):
            run_history.prefix = HistoryPrefix(
                tuple(frame_sizes), count, tuple(item.copy() for item in skeletons)
            )
            run_history = None
        start = total
        for message in frame.messages:
            source = sources.get(message.message_id)
            count += 1
            # Only unchanged, persisted messages can be recovered directly from the ledger.
            if source is message and message.seq > 0 and not message.meta.get("upload_blocks"):
                if last_seq and message.seq == last_seq + 1:
                    skeletons[-1]["through_message_id"] = message.message_id
                else:
                    skeletons.append(
                        {"message_id": message.message_id, "through_message_id": message.message_id}
                    )
                last_seq = message.seq
                total += _message_tokens(message)
            else:
                last_seq = 0
                value = provider_message(message)
                total += _estimate(value)
                skeletons.append(_skeleton(value, source))
        frame_sizes.append(total - start)
    data = request.header.context | {
        "manifest": {"system_prompt": request.system_prompt, "tools": tools, "messages": skeletons},
        "metrics": {
            "estimated_input_tokens": total,
            "estimated_fixed_tokens": fixed,
            "budget": asdict(budget) if budget else None,
        },
    }
    return (
        replace(request, header=replace(request.header, context=cast(JsonObject, data))),
        fixed,
        tuple(frame_sizes),
    )


def _materialize(
    skeleton: dict[str, Any],
    sources: Iterator[MessageRecord],
    resources: ResourceStorePort,
    session_id: str,
) -> Iterator[dict[str, Any]]:
    if "literal" in skeleton:
        yield skeleton["literal"]
        return
    source = next(sources, None)
    if source is None or source.message_id != skeleton["message_id"]:
        raise ValueError("Missing request message")
    if "through_message_id" in skeleton:
        while source is not None:
            yield provider_message(source)
            if source.message_id == skeleton["through_message_id"]:
                return
            source = next(sources, None)
        raise ValueError("Incomplete request history")
    original = provider_message(source)
    content = []
    for block in skeleton["content"]:
        if isinstance(block, int):
            content.append(original["content"][block])
        elif resource := block.get("resource_id"):
            with resources.open(session_id, resource) as stream:
                data = base64.b64encode(stream.read()).decode("ascii")
            mime = block["media_type"]
            prefix = block.get("uri_prefix") or f"data:{mime};base64"
            content.append({"type": block["type"], "media_type": mime, "uri": f"{prefix},{data}"})
        else:
            content.append(block)
    yield (
        original
        | {k: skeleton[k] for k in ("role", "semantic_tag", "semantic_attributes")}
        | {"content": content}
    )


def inspect_request(
    query: ContextQueryPort, resources: ResourceStorePort, session_id: str, *, content: bool
) -> dict[str, Any]:
    latest = (
        query.get_latest_request(session_id, include_messages=True)
        if content
        else query.get_latest_request_status(session_id)
    )
    if latest is None:
        return {"context_status": None}
    header = latest.header
    usage = header.usage
    output: dict[str, Any] = {
        "context_status": {
            "context_id": header.request_id,
            "run_id": latest.run_id,
            "session_id": session_id,
            "prepared_at": header.created_at.isoformat(),
            "completed_at": latest.settlement.at.isoformat()
            if latest.settlement and not latest.settlement.interrupted
            else None,
            "interrupted_at": latest.settlement.at.isoformat()
            if latest.settlement and latest.settlement.interrupted
            else None,
            "response_message_id": latest.settlement.response_id if latest.settlement else None,
            "metrics": header.context["metrics"],
            "model_route": header.model_route,
            "provider_id": usage.provider if usage else None,
            "endpoint_id": usage.endpoint_id if usage else None,
            "model_id": usage.model if usage else None,
            "active_compaction_id": header.context["previous_id"],
            "provider_reported_input_tokens": usage.input_tokens if usage else None,
            "provider_reported_cache_read_tokens": usage.cache_read_tokens if usage else None,
        },
    }
    if content:
        manifest = cast(dict[str, Any], header.context["manifest"])
        sources = iter(latest.messages)
        output["provider_context"] = manifest | {
            "messages": [
                message
                for item in manifest["messages"]
                for message in _materialize(item, sources, resources, session_id)
            ]
        }
    return output

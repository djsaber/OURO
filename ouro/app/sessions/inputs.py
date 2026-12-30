from dataclasses import replace

from ouro.kernel.errors import ConflictError
from ouro.kernel.exchange import related
from ouro.kernel.message import MessageMeta, MessageRecord, MessageRole
from ouro.kernel.ports.storage import SessionReadPort
from ouro.kernel.session import INPUT_REFERENCE_LIMIT, QueuedInput, SessionSnapshot
from ouro.kernel.values import Json, JsonObject


def input_message(item: QueuedInput) -> MessageRecord:
    value = item.payload.get("content", item.payload.get("text", ""))
    content: str | list[JsonObject]
    if isinstance(value, str):
        content = value
    elif isinstance(value, list) and all(isinstance(block, dict) for block in value):
        content = [block for block in value if isinstance(block, dict)]
    else:
        raise ValueError("input requires text or content blocks")
    resources = item.payload.get("resource_ids", [])
    if not isinstance(resources, list) or not all(isinstance(r, str) for r in resources):
        raise ValueError("resource_ids must be a list of resource identities")
    role: MessageRole = "user" if item.source in {"user", "task"} else "harness"
    source_id = None
    if item.source == "host":
        source_id = item.payload.get("host_source_id")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("Host input requires a source identity")
    if item.source in {"plugin", "host"}:
        if resources or item.payload.get("attachments"):
            raise ValueError("Only user and delegated inputs may introduce file references")
        match item.payload.get("role", "harness"):
            case "user":
                role = "user"
            case "system":
                role = "system"
            case "assistant":
                role = "assistant"
            case "harness":
                role = "harness"
            case _:
                raise ValueError("Unsupported input role")
    attributes = item.payload.get("semantic_attributes") or {}
    if not isinstance(attributes, dict) or not all(isinstance(v, str) for v in attributes.values()):
        raise ValueError("semantic attributes must be strings")
    batch = item.payload.get("session_input_batch_id")
    tag = item.payload.get("semantic_tag")
    delegation = item.payload.get("delegation_id")
    return MessageRecord(
        role,
        content,
        input_id=item.input_id,
        resource_ids=tuple(r for r in resources if isinstance(r, str)),
        meta=MessageMeta(
            host_source_id=source_id if isinstance(source_id, str) else None,
            delegation_id=delegation if isinstance(delegation, str) else None,
            references={
                key: item.payload[key]
                for key in ("attachments", "skills", "sessions")
                if item.payload.get(key)
            },
            session_input_source=item.source,
            session_input_batch_id=batch if isinstance(batch, str) else None,
            semantic_tag=tag if isinstance(tag, str) else None,
            semantic_attributes={key: v for key, v in attributes.items() if isinstance(v, str)},
        ),
    )


def admit_references(
    query: SessionReadPort, reader: SessionSnapshot, item: QueuedInput
) -> QueuedInput:
    refs = item.payload.get("sessions", [])
    if not isinstance(refs, list) or len(refs) > INPUT_REFERENCE_LIMIT:
        raise ValueError(f"sessions must be a list of up to {INPUT_REFERENCE_LIMIT} references")
    if not refs:
        return item
    if item.source != "user":
        raise ValueError("only user input can reference sessions")
    seen = set()
    normalized: list[Json] = []
    previous = 0
    length = len(input_message(item).text)
    for ref in refs:
        if not isinstance(ref, dict) or ref.keys() - {
            "session_id",
            "title",
            "order",
            "text_offset",
        }:
            raise ValueError("invalid session reference")
        sid = ref.get("session_id")
        offset, order = ref.get("text_offset", length), ref.get("order", 0)
        if (
            not isinstance(sid, str)
            or not sid
            or type(offset) is not int
            or not previous <= offset <= length
            or type(order) is not int
            or order < 0
        ):
            raise ValueError("invalid session reference identity or position")
        previous = offset
        if sid == "main" and reader.side_owner:
            sid = reader.side_owner
        if sid in seen:
            continue
        target = query.get_session(sid)
        if not related(reader, target):
            raise ConflictError("session reference must name a related conversation")
        seen.add(sid)
        normalized.append(
            {"session_id": sid, "title": target.ui.title, "text_offset": offset, "order": order}
        )
    return replace(item, payload=item.payload | {"sessions": normalized})

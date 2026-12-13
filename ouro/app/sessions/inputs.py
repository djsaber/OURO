from ouro.kernel.message import MessageRecord, MessageRole
from ouro.kernel.session import QueuedInput
from ouro.kernel.values import JsonObject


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
    attribution: JsonObject = {}
    if item.source == "host":
        source_id = item.payload.get("host_source_id")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("Host input requires a source identity")
        attribution["host_source_id"] = source_id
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
    return MessageRecord(
        role,
        content,
        input_id=item.input_id,
        resource_ids=tuple(r for r in resources if isinstance(r, str)),
        meta={
            **attribution,
            "input": item.payload,
            "session_input_source": item.source,
            "session_input_batch_id": item.payload.get("session_input_batch_id"),
            "semantic_tag": item.payload.get("semantic_tag"),
            "semantic_attributes": item.payload.get("semantic_attributes"),
        },
    )

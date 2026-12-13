"""Freeze published source excerpts for a side conversation at its delivery cursor."""

import json
from typing import Any

from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord, context_frames
from ouro.kernel.ports.storage import SessionQueryPort
from ouro.kernel.provider_input import provider_message
from ouro.kernel.session import SessionSnapshot


def excerpt(message: MessageRecord) -> str | None:
    if message.meta.get("incomplete") or message.role not in {"user", "assistant", "tool_result"}:
        return None
    visible = provider_message(message)
    if visible["role"] == "harness":
        return None
    parts = []
    for part in visible["content"]:
        if part["type"] == "text":
            parts.append(part["text"])
        elif part["type"] == "skill_activation":
            parts.append("/" + part["name"])
        else:
            parts.append("[" + part["type"] + "]")
    parts.extend(
        f"{c['name']}({json.dumps(c['arguments'], ensure_ascii=False)})"
        for c in visible["tool_calls"]
    )
    label = message.role
    if result := visible["tool_result"]:
        label = result["tool_name"] + (" error" if result["is_error"] else " result")
    return f"[{label}] " + "\n".join(parts) if parts else None


def progress(
    query: SessionQueryPort, target: SessionSnapshot, budget: int
) -> dict[str, Any] | None:
    lineage = target.lineage
    if lineage is None or lineage.kind != "side":
        return None
    source = query.get_session(lineage.source_id)
    seq, anchor = lineage.source_seq, lineage.fork_message_id
    page = query.list_messages(target.meta.session_id)
    while page.messages:
        receipt = next(
            (
                history
                for msg in reversed(page.messages)
                if isinstance(body := msg.meta.get("input"), dict)
                and isinstance(history := body.get("source_history"), dict)
                and history.get("session_id") == lineage.source_id
                and history.get("entries")
            ),
            None,
        )
        if receipt:
            end = receipt["entries"]
            assert isinstance(end, list) and isinstance(end[-1], dict)
            seq, anchor = int(str(end[-1]["sequence"])), str(end[-1]["message_id"])
            break
        if page.next_before_seq is None:
            break
        page = query.list_messages(target.meta.session_id, before_seq=page.next_before_seq)
    if anchor:
        row = query.list_messages(lineage.source_id, message_id=anchor).messages
        if not row or row[0].seq != seq:
            raise ConflictError("Source history was rewritten. Open another side conversation.")
    original_seq = seq
    newer: list[MessageRecord] = []
    while True:
        page = query.list_messages(lineage.source_id, after_seq=seq)
        if page.history_epoch != source.state.history_epoch:
            raise ConflictError("Source history changed while reading progress")
        newer.extend(page.messages)
        if page.next_after_seq is None:
            break
        seq = page.next_after_seq
    entries = []
    remaining = budget
    for frame in context_frames(tuple(newer)):
        pending = set()
        for m in frame.messages:
            if isinstance(m.content, list):
                for b in m.content:
                    key = (m.run_id, m.turn_id, b.get("tool_call_id"))
                    if b.get("type") == "tool_call":
                        pending.add(key)
                    if b.get("type") == "tool_result" and b.get("producer", "model") == "model":
                        pending.discard(key)
        if pending:
            break
        texts = [text for m in frame.messages if (text := excerpt(m))]
        if not texts:
            continue
        end_msg = frame.messages[-1]
        text = "\n".join(texts)
        cost = (len(text.encode("utf8")) + 3) // 4 + 1
        omitted = cost > budget
        if omitted:
            text = f"[Source messages through {end_msg.seq} omitted: exceeds the input budget.]"
            cost = len(text) // 4 + 1
        if cost > remaining:
            break
        remaining -= cost
        entries.append(
            {
                "text": text,
                "sequence": end_msg.seq,
                "message_id": end_msg.message_id,
                "omitted": omitted,
            }
        )
    if not entries:
        return None
    return {
        "session_id": lineage.source_id,
        "history_epoch": source.state.history_epoch,
        "after": {"sequence": original_seq, "message_id": anchor} if anchor else None,
        "entries": entries,
    }

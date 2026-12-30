"""Pair cross-session evidence with its user input, without changing authored text."""

import json
from collections.abc import Callable, Iterator
from dataclasses import replace

from .errors import MissingRecordError
from .exchange import SessionWindow, related, render
from .host_tools import READ_SESSION
from .message import MessageRecord
from .session import SessionSnapshot
from .values import JsonObject

PREVIEW_CHARS = 8192


def preview(window: SessionWindow, budget: int) -> tuple[int, MessageRecord | None, str]:
    """Keep only the opening and tail in memory. A zero budget requests metadata only."""
    start = 0
    last = None
    summary = window.summary
    # A cumulative summary may contain inherited or already delivered content.
    lineage = window.target.lineage
    if window.marks.delivered or (lineage and lineage.side_owner and lineage.source_seq):
        summary = None
    text = ""
    omitted = "\n[Middle omitted. Use ReadSession with start_seq for details.]\n"
    for group in window.groups:
        start = start or group[0].seq
        last = group[-1]
        if not budget:
            continue
        if summary and last.seq <= summary[0]:
            if not text:
                text = f"[Summary through {summary[0]}]\n{summary[1]}"
        else:
            text += ("\n" if text else "") + render(group)
        if len(text) > budget:
            available = budget - len(omitted)
            head = available // 3
            text = text[:head] + omitted + text[-(available - head) :]
    if not last and budget:
        text = "No new messages. Use ReadSession with start_seq to revisit earlier history."
    return start, last, text


def _targets(message: MessageRecord) -> tuple[str, ...]:
    body = message.meta.get("input")
    if not isinstance(body, dict):
        return ()
    refs = body.get("sessions")
    if not isinstance(refs, list):
        return ()
    return tuple(str(ref["session_id"]) for ref in refs if isinstance(ref, dict))


def consume_inputs(
    reader: SessionSnapshot,
    messages: tuple[MessageRecord, ...],
    observe: Callable[[str, bool], SessionWindow],
) -> Iterator[MessageRecord]:
    """Yield each frame before observing the next input in the same transaction."""
    inputs = {
        m.input_id: _targets(m)
        for m in messages
        if m.input_id and m.meta.get("session_input_source") == "user"
    }
    owner = reader.side_owner
    if owner and any(owner in refs for refs in inputs.values()):
        owner = None
    for message in messages:
        if message.input_id and message.input_id in inputs:
            yield from context_records(message, inputs[message.input_id], owner, reader, observe)
        else:
            yield message


def context_records(
    message: MessageRecord,
    targets: tuple[str, ...],
    owner: str | None,
    reader: SessionSnapshot,
    observe: Callable[[str, bool], SessionWindow],
) -> tuple[MessageRecord, ...]:
    records = []
    batch = message.meta.get("session_input_batch_id") or message.input_id
    standalone = bool(targets) and message.role == "user" and not message.has_body
    requests = [(target, False) for target in targets]
    if owner:
        requests.insert(0, (owner, True))
    for target, notice in requests:
        meta: JsonObject = {
            "session_input_batch_id": batch,
            "session_receipt_for": message.input_id,
            "semantic_tag": "session-update" if notice else "session-reference",
        }
        try:
            window = observe(target, notice)
            if not related(reader, window.target):
                raise MissingRecordError(target)
        except MissingRecordError:
            if not notice:
                records.append(
                    MessageRecord("harness", f"Session {target} unavailable.", meta=meta)
                )
            continue
        marks = window.marks
        revised = marks.notice_revised if notice else marks.revised
        start, last, excerpt = preview(window, 0 if notice else PREVIEW_CHARS // len(targets))
        if notice and not (last or revised):
            continue
        info: JsonObject = {"session_id": target, "status": window.target.state.status}
        if not notice:
            info["tool"] = READ_SESSION
        if revised:
            info["history_revised"] = True
        if last:
            info["start_seq"] = start
            info["end_seq"] = last.seq
        if last or revised:
            meta["session_observations"] = [window.observation(last, notice=notice)]
        text = json.dumps(info, ensure_ascii=False, separators=(",", ":"))
        if not notice:
            text += "\n" + excerpt
        records.append(MessageRecord("harness", text, meta=meta))
    if not records:
        return (message,)
    if standalone:
        # The final reference owns the original input and message identities so
        # edits remove the whole batch and a fork can restore the exact draft.
        last = records.pop()
        return (
            *records,
            replace(message, role="harness", content=last.content, meta=message.meta | last.meta),
        )
    return (*records, replace(message, meta=message.meta | {"session_input_batch_id": batch}))

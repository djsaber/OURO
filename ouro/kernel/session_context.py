"""Pair cross-session evidence with its user input, without changing authored text."""

import json
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import replace

from ouro.kernel.message import MessageMeta

from .errors import MissingRecordError
from .exchange import SessionWindow, Watermarks, related, render
from .host_tools import READ_SESSION
from .message import MessageRecord
from .session import SessionSnapshot
from .values import JsonObject

PREVIEW_CHARS = 8192


def preview(window: SessionWindow, budget: int) -> tuple[int, MessageRecord | None, str]:
    """Read the opening, then seek directly to the tail if it does not fit."""
    chunks: list[str] = []
    length = start = 0
    last = None
    groups = iter(window.groups)
    for group in groups:
        start = start or group[0].seq
        last = group[-1]
        if not budget:
            continue
        if window.summary and last.seq <= window.summary[0]:
            through, summary = window.summary
            chunk = f"[Summary through {through}]\n{summary}"
        else:
            chunk = render(group)
        length += len(chunk) + bool(chunks)
        chunks.append(chunk)
        if length > budget:
            break
    if not last and budget:
        return (
            0,
            None,
            "No new messages. Use ReadSession with start_seq to revisit earlier history.",
        )
    text = "\n".join(chunks)
    if length <= budget:
        return start, last, text

    omitted = "\n[Middle omitted. Use ReadSession with start_seq for details.]\n"
    available = max(0, budget - len(omitted))
    head = available // 3
    tail = available - head
    assert last is not None
    if not tail:
        return start, last, text[:budget]
    if window.reverse_groups is None:
        # A forward-only reader can still retain the suffix in bounded memory.
        ending = deque(text[-tail:], maxlen=tail)
        for group in groups:
            last = group[-1]
            ending.extend("\n" + render(group))
        return start, last, text[:head] + omitted + "".join(ending)

    final = last
    suffix: list[str] = []
    size = 0
    for group in window.reverse_groups:
        if group[-1].seq <= last.seq:
            break
        chunk = render(group)
        if not suffix:
            final = group[-1]
        suffix.append(chunk)
        size += len(chunk) + 1
        if size > tail:
            break
    end = "\n".join((text[-tail:], *reversed(suffix)))
    return start, final, text[:head] + omitted + end[-tail:]


def session_targets(message: MessageRecord) -> tuple[str, ...]:
    refs = message.meta.references.get("sessions")
    if not isinstance(refs, list):
        return ()
    return tuple(str(ref["session_id"]) for ref in refs if isinstance(ref, dict))


def consume_inputs(
    reader: SessionSnapshot,
    messages: tuple[MessageRecord, ...],
    observe: Callable[[str, bool], SessionWindow],
) -> Iterator[MessageRecord]:
    """A preview exhausts its target in this snapshot, even before any inserts."""
    inputs = {
        m.input_id: session_targets(m)
        for m in messages
        if m.input_id and m.meta.session_input_source == "user"
    }
    owner = reader.side_owner
    if owner and any(owner in refs for refs in inputs.values()):
        owner = None
    consumed: dict[tuple[str, bool], SessionWindow] = {}

    def unread(target: str, notice: bool) -> SessionWindow:
        key = (target, notice)
        if key not in consumed:
            window = observe(target, notice)
            # Repeated references still own a receipt, but no content or revision.
            consumed[key] = SessionWindow(window.target, Watermarks(), ())
            return window
        return consumed[key]

    for message in messages:
        if message.input_id and message.input_id in inputs:
            yield from context_records(message, inputs[message.input_id], owner, reader, unread)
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
    batch = message.meta.session_input_batch_id or message.input_id
    standalone = bool(targets) and message.role == "user" and not message.has_body
    requests = [(target, False) for target in targets]
    if owner:
        requests.insert(0, (owner, True))
    for target, notice in requests:
        meta = MessageMeta(
            session_input_batch_id=batch,
            input_receipt_for=message.input_id,
            semantic_tag="session-update" if notice else "session-reference",
        )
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
            meta = replace(meta, session_observations=[window.observation(last, notice=notice)])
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
            replace(
                message,
                role="harness",
                content=last.content,
                meta=replace(
                    last.meta,
                    references=message.meta.references,
                    session_input_source=message.meta.session_input_source,
                ),
            ),
        )
    return (*records, replace(message, meta=replace(message.meta, session_input_batch_id=batch)))

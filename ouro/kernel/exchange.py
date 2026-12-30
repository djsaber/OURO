"""Public, committed session history and evidence of what another session observed."""

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from .host_tools import READ_SESSION
from .message import ExchangeKey, MessageRecord, exchange_parts
from .provider_input import provider_message
from .session import SessionKind, SessionSnapshot, SessionStatus
from .tool import ToolCallRecord, ToolOutcomeRecord
from .values import JsonObject

SESSION_PAGE_SIZE = 20


@dataclass(frozen=True, slots=True)
class SessionListing:
    session_id: str
    title: str
    kind: SessionKind
    status: SessionStatus
    archived: bool
    side_owner: str | None
    committed_seq: int


def read_observation(call: ToolCallRecord, outcome: ToolOutcomeRecord) -> JsonObject | None:
    """Only successful host reads can advance delivery, including inside a program."""
    if call.tool_name != READ_SESSION or outcome.is_error:
        return None
    if outcome.session_observation is not None:
        return outcome.session_observation
    observation = call.host.get("session_observation")
    return observation if isinstance(observation, dict) else None


def related(reader: SessionSnapshot, target: SessionSnapshot) -> bool:
    return (
        reader.meta.kind == target.meta.kind == "primary"
        and reader.meta.session_id != target.meta.session_id
        and (reader.side_owner or reader.meta.session_id)
        == (target.side_owner or target.meta.session_id)
    )


@dataclass(frozen=True, slots=True)
class Watermarks:
    delivered: int = 0
    notified: int = 0
    revised: bool = False
    notice_revised: bool = False


def watermarks(
    target: str,
    evidence: Iterable[JsonObject],
    matches: Callable[[int, str], bool],
    baseline: Watermarks | None = None,
) -> Watermarks:
    """Replay only surviving observations. A removed anchor invalidates just its channel."""
    baseline = baseline or Watermarks()
    delivered, notified = baseline.delivered, baseline.notified
    revised, notice_revised = baseline.revised, baseline.notice_revised
    for row in evidence:
        if row.get("session_id") != target:
            continue
        seq, anchor = row.get("through_seq"), row.get("message_id")
        if type(seq) is not int or seq < 0:
            continue
        valid = seq == 0 or isinstance(anchor, str) and matches(seq, anchor)
        if row.get("notice") is not True:
            revised = not valid
            if valid:
                delivered = max(delivered, seq)
        notice_revised = not valid
        if valid:
            notified = max(notified, seq)
    return Watermarks(delivered, notified, revised, notice_revised)


def exchanges(messages: Iterable[MessageRecord]) -> Iterator[tuple[MessageRecord, ...]]:
    """A request and every matching receipt form one indivisible page item."""
    pending: set[ExchangeKey] = set()
    group: list[MessageRecord] = []
    for msg in messages:
        if msg.meta.incomplete or msg.role not in {"user", "assistant", "tool_result"}:
            continue
        if msg.meta.session_input_source in {"plugin", "host"}:
            continue
        if msg.role == "tool_result" and not pending:
            continue
        group.append(msg)
        for key, request in exchange_parts(msg):
            if request:
                pending.add(key)
            else:
                pending.discard(key)
        if not pending:
            yield tuple(group)
            group.clear()


def render(group: tuple[MessageRecord, ...], *, full: bool = False) -> str:
    rows = []
    for msg in group:
        if not full and msg.role == "tool_result" and isinstance(msg.content, list):
            for block in msg.content:
                if block["type"] == "tool_result":
                    status = "error" if block.get("is_error") else "ok"
                    rows.append(f"[{msg.seq} {block['name']} {status}] ")
            continue
        view = provider_message(msg)
        parts = []
        content = (
            msg.content if msg.role == "user" and isinstance(msg.content, list) else view["content"]
        )
        for block in content:
            if block["type"] == "text":
                parts.append(str(block["text"]))
            elif block["type"] == "skill_activation":
                parts.append("/" + str(block["name"]))
            else:
                parts.append("[" + str(block["type"]) + "]")
        label = msg.role
        if full:
            parts.extend(
                f"{c['name']}({json.dumps(c['arguments'], ensure_ascii=False)})"
                for c in view["tool_calls"]
            )
        if result := view["tool_result"]:
            label = result["tool_name"] + (" error" if result["is_error"] else " ok")
        if parts or msg.role != "assistant":
            rows.append(f"[{msg.seq} {label}] " + "\n".join(parts))
    return "\n".join(rows)


@dataclass(frozen=True, slots=True)
class SessionWindow:
    target: SessionSnapshot
    marks: Watermarks
    groups: Iterable[tuple[MessageRecord, ...]]
    summary: tuple[int, str] | None = None
    contiguous: bool = True
    reverse_groups: Iterable[tuple[MessageRecord, ...]] | None = None

    def observation(self, last: MessageRecord | None, *, notice: bool = False) -> JsonObject:
        return {
            "session_id": self.target.meta.session_id,
            "through_seq": last.seq if last else 0,
            "message_id": last.message_id if last else None,
            "notice": notice,
        }

"""Session discovery and bounded public history through the ordinary tool pipeline."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Any

from ouro.kernel.errors import MissingRecordError
from ouro.kernel.exchange import SESSION_PAGE_SIZE, SessionWindow, render
from ouro.kernel.host_tools import LIST_SESSIONS
from ouro.kernel.permissions import AuthorizationRequirement
from ouro.kernel.ports.storage import SessionQueryPort
from ouro.kernel.ports.tools import ResolvedToolCall
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject

READ_PAGE_CHARS = 16_000


def discover(query: SessionQueryPort, reader: SessionSnapshot, args: dict[str, Any]) -> JsonObject:
    sid = reader.meta.session_id
    scope = args.get("scope", "related")
    limit = args.get("limit", SESSION_PAGE_SIZE)
    skip = args.get("offset", 0)
    needle = args.get("query", "").casefold()
    entries: list[Json] = []
    rows = query.discover_sessions(reader, scope, needle, limit + 1, skip)
    for row in rows[:limit]:
        owner = row.side_owner
        relation = "other"
        if row.kind == "subagent":
            relation = "subagent"
        elif row.session_id == reader.side_owner:
            relation = "main"
        elif owner == sid:
            relation = "side"
        elif owner and owner == reader.side_owner:
            relation = "sibling"
        entries.append(
            {
                "session_id": row.session_id,
                "title": row.title,
                "relationship": relation,
                "status": row.status,
                "committed_seq": row.committed_seq,
                "archived": row.archived,
            }
        )
    return {"sessions": entries, "next_offset": skip + limit if len(rows) > limit else None}


def page(window: SessionWindow, args: dict[str, Any]) -> tuple[JsonObject, JsonObject | None]:
    marks = window.marks
    start = args.get("start_seq", 1 if "end_seq" in args else marks.delivered + 1)
    end = args.get("end_seq")
    if end is not None and end < start:
        raise ValueError("end_seq must not precede start_seq")
    entries: list[Json] = []
    remaining = READ_PAGE_CHARS
    next_seq = None
    contiguous = window.contiguous
    last = None
    empty = True
    for group in window.groups:
        empty = False
        first, tail = group[0], group[-1]
        if tail.seq < start:
            if tail.seq > marks.delivered:
                contiguous = False
            continue
        if end is not None and first.seq > end:
            break
        if len(entries) >= args.get("limit", SESSION_PAGE_SIZE) or remaining <= 0:
            next_seq = first.seq
            break
        text = render(group, full=args.get("detail") == "full")
        if len(text) > remaining and entries:
            next_seq = first.seq
            break
        entries.append(
            {
                "start_seq": first.seq,
                "end_seq": tail.seq,
                "text": text[:remaining],
                "truncated": len(text) > remaining,
            }
        )
        remaining -= len(text)
        last = tail
    data: JsonObject = {
        "session_id": window.target.meta.session_id,
        "status": window.target.state.status,
        "history_revised": marks.revised,
        "entries": entries,
        "next_seq": next_seq,
    }
    observed = contiguous and (
        last is not None and last.seq > marks.delivered or empty and marks.revised
    )
    return data, window.observation(last) if observed else None


class SessionTools:
    def __init__(
        self,
        query: SessionQueryPort,
        requirement: Callable[[SessionSnapshot, ToolDefinition], AuthorizationRequirement],
    ) -> None:
        self.query = query
        self.requirement = requirement

    def authorize(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> ResolvedToolCall:
        return ResolvedToolCall(
            self.requirement(session, definition), None, partial(self._invoke, session)
        )

    async def _invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, answer: JsonObject | None
    ) -> ToolOutcomeRecord:
        try:
            return await asyncio.to_thread(self._run, session, call)
        except (MissingRecordError, ValueError) as exc:
            return call.outcome({"content": f"Session unavailable or invalid request: {exc}"}, True)

    def _run(self, session: SessionSnapshot, call: ToolCallRecord) -> ToolOutcomeRecord:
        args: dict[str, Any] = call.arguments
        evidence = None
        if call.tool_name == LIST_SESSIONS:
            data = discover(self.query, session, args)
        else:
            sid = session.meta.session_id
            target = args["session_id"]
            if target == sid:
                raise ValueError("Choose another session")
            parent = call.host.get("parent_call_id")
            program = None
            if isinstance(parent, str) and session.state.active_run_id:
                program = (session.state.active_run_id, str(call.host["submission_id"]), parent)
            with self.query.session_window(
                sid,
                target,
                program=program,
                start_seq=args.get("start_seq"),
                end_seq=args.get("end_seq"),
                full=args.get("detail") == "full",
            ) as window:
                data, evidence = page(window, args)
        result: JsonObject = {"structured": data, "content": json.dumps(data, ensure_ascii=False)}
        return replace(call.outcome(result), session_observation=evidence)

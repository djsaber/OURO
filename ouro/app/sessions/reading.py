"""Session discovery and bounded public history through the ordinary tool pipeline."""

import asyncio
import json
from functools import partial
from typing import Any

from ouro.kernel.errors import MissingRecordError
from ouro.kernel.exchange import SESSION_PAGE_SIZE, SessionWindow, read_observation, render
from ouro.kernel.host_tools import LIST_SESSIONS
from ouro.kernel.ports.storage import SessionQueryPort, ToolHistoryPort
from ouro.kernel.ports.tools import ResolvedToolCall
from ouro.kernel.session import SessionListQuery, SessionSnapshot, SessionSummary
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
    offset = 0
    while True:
        request = SessionListQuery(
            archived=None,
            related_to=sid if scope == "related" else None,
            workspace=reader.meta.workspace if scope == "workspace" else None,
            offset=offset,
        )
        rows = query.list_sessions(request)
        for row in rows:
            if not isinstance(row, SessionSummary) or row.session_id == sid:
                continue
            if scope == "workspace" and row.meta.workspace != reader.meta.workspace:
                continue
            if needle not in row.title.casefold() and needle not in row.session_id.casefold():
                continue
            if skip:
                skip -= 1
                continue
            if len(entries) == limit:
                return {"sessions": entries, "next_offset": args.get("offset", 0) + limit}
            owner = row.lineage.side_owner if row.lineage else None
            relation = "other"
            if row.meta.kind == "subagent":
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
                    "committed_seq": row.message_count,
                    "archived": row.ui.archived,
                }
            )
        if len(rows) < request.limit:
            return {"sessions": entries, "next_offset": None}
        offset += len(rows)


def page(window: SessionWindow, args: dict[str, Any]) -> tuple[JsonObject, JsonObject | None]:
    marks = window.marks
    start = args.get("start_seq", 1 if "end_seq" in args else marks.delivered + 1)
    end = args.get("end_seq")
    if end is not None and end < start:
        raise ValueError("end_seq must not precede start_seq")
    entries: list[Json] = []
    remaining = READ_PAGE_CHARS
    next_seq = None
    contiguous = True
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
    def __init__(self, query: SessionQueryPort, history: ToolHistoryPort) -> None:
        self.query = query
        self.history = history

    def authorize(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> ResolvedToolCall:
        return ResolvedToolCall("allow", None, partial(self._invoke, session))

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
            extra: tuple[JsonObject, ...] = ()
            parent = call.host.get("parent_call_id")
            if isinstance(parent, str) and session.state.active_run_id:
                prior = self.history.list_calls(
                    sid,
                    session.state.active_run_id,
                    str(call.host["submission_id"]),
                    parent_call_id=parent,
                )
                extra = tuple(
                    obs
                    for step, outcome in zip(prior.latest, prior.results(), strict=True)
                    if (obs := read_observation(step, outcome))
                )
            with self.query.session_window(
                sid, target, extra=extra, explicit="start_seq" in args or "end_seq" in args
            ) as window:
                data, evidence = page(window, args)
        result: JsonObject = {"structured": data, "content": json.dumps(data, ensure_ascii=False)}
        if evidence:
            result["session_observation"] = evidence
        return call.outcome(result)

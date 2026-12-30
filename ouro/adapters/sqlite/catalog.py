"""Indexed session catalog and host-facing summary projections."""

import json
import sqlite3
from datetime import datetime

from ouro.kernel.exchange import SessionListing
from ouro.kernel.session import (
    CatalogEntry,
    SessionCatalogIssue,
    SessionListQuery,
    SessionSnapshot,
    SessionSummary,
)

from .exchange import PUBLIC_MESSAGES
from .records import LINEAGE_COLUMNS, lineage, meta, ui

_STATUS = """CASE
 WHEN r.status IN ('queued','running') OR r.suspend_reason='child_wait' THEN 'active'
 WHEN r.suspend_reason='approval' THEN 'waiting_approval'
 WHEN r.suspend_reason='user_input' THEN 'waiting_user'
 WHEN r.termination_reason='paused' THEN 'paused'
 WHEN r.termination_reason='failed' OR s.status='failed' THEN 'failed'
 WHEN r.run_id IS NOT NULL OR s.last_message_id IS NOT NULL THEN 'completed'
 ELSE 'idle' END"""
_PREVIEW = """CASE WHEN m.role IN ('user','assistant') THEN
 COALESCE(m.text_content,(SELECT group_concat(json_extract(b.value,'$.text'),'')
 FROM json_each(CASE WHEN json_valid(m.content_json) THEN m.content_json END) b
 WHERE b.type='object' AND json_extract(b.value,'$.type')='text'),'')
 ELSE '' END"""


# Drive lookups from the small family, even when the archived/order index is available.
_RELATED = """(
 WITH owner(id) AS (
  SELECT coalesce(l.source_id,r.session_id) FROM sessions r
  LEFT JOIN session_lineage l ON l.session_id=r.session_id AND l.kind='side'
  WHERE r.session_id=? AND r.kind='primary'
 )
 SELECT id FROM owner UNION ALL
 SELECT session_id FROM session_lineage WHERE source_id=(SELECT id FROM owner) AND kind='side'
) family CROSS JOIN sessions s ON s.session_id=family.id AND s.kind='primary'"""


def discover_sessions(
    db: sqlite3.Connection,
    reader: SessionSnapshot,
    scope: str,
    needle: str,
    limit: int,
    offset: int,
) -> list[SessionListing]:
    """Page just the fields used by ListSessions. A NULL workspace is a real scope."""
    sid = reader.meta.session_id
    source = "sessions s"
    where = "s.session_id<>?"
    args: list[str | int | None] = [sid]
    if scope == "related":
        source = _RELATED
        args.append(sid)
    elif scope == "workspace":
        where += " AND s.workspace IS ?"
        args.append(reader.meta.workspace)
    if needle:
        where += " AND (instr(casefold(s.title),?) OR instr(casefold(s.session_id),?))"
        args.extend([needle, needle])
    rows = db.execute(
        "SELECT s.session_id,s.title,s.kind,s.status,s.archived,l.source_id,"
        "coalesce((SELECT CASE WHEN l.source_id IS NOT NULL AND "
        "json_extract(meta_json,'$.source_message_id') IS NOT NULL THEN 0 ELSE seq END "
        f"FROM messages WHERE session_id=s.session_id AND {PUBLIC_MESSAGES} "
        f"ORDER BY seq DESC LIMIT 1),0) FROM {source} LEFT JOIN session_lineage l "
        f"ON l.session_id=s.session_id AND l.kind='side' WHERE {where} "
        "ORDER BY s.pinned DESC,s.last_activity_at DESC,s.session_id LIMIT ? OFFSET ?",
        (*args, limit, offset),
    )
    return [
        SessionListing(sid, title, kind, status, bool(archived), owner, seq)
        for sid, title, kind, status, archived, owner, seq in rows
    ]


def tree_members_sql(from_catalog: bool) -> str:
    seeds = (
        "SELECT session_id FROM sessions WHERE session_id=?"
        if from_catalog
        else "SELECT session_id FROM sessions WHERE root_session_id="
        "(SELECT root_session_id FROM sessions WHERE session_id=?)"
    )
    return f"""WITH RECURSIVE members(id) AS (
        {seeds}
        UNION SELECT s.session_id FROM sessions s JOIN members m ON s.parent_session_id=m.id
        UNION SELECT l.session_id FROM session_lineage l JOIN members m ON l.source_id=m.id
        WHERE l.kind='side'
    ) SELECT id FROM members"""


def list_sessions(db: sqlite3.Connection, query: SessionListQuery) -> list[CatalogEntry]:
    if query.limit < 1 or query.offset < 0:
        raise ValueError("invalid session page")
    args: list[str | int] = []
    conditions = []
    source = _RELATED if query.related_to is not None else "sessions s"
    if query.related_to is not None:
        conditions.append("s.session_id<>?")
        args.extend([query.related_to] * 2)
    if query.side_of is not None:
        conditions.append("l.source_id=? AND l.kind='side'")
        args.append(query.side_of)
    if query.side_of is not None and query.related_to is None:
        source = "session_lineage l CROSS JOIN sessions s ON l.session_id=s.session_id"
    else:
        source += " LEFT JOIN session_lineage l ON l.session_id=s.session_id"
    if query.ready_only:
        conditions.append(
            "(s.status='running' AND s.active_run_id IS NOT NULL OR "
            "s.status IN ('idle','failed') AND s.queue_paused=0 "
            "AND EXISTS(SELECT 1 FROM queued_inputs q "
            "WHERE q.session_id=s.session_id AND q.status='pending'))"
        )
    if query.mode_owners:
        conditions.append(
            "s.session_id IN ("
            "SELECT s2.session_id FROM sessions s2 "
            "JOIN mode_versions mv ON mv.session_id=s2.session_id AND mv.version=s2.mode_version "
            "WHERE s2.mode_version IS NOT NULL AND EXISTS ("
            "SELECT 1 FROM json_each(mv.modes_json) m "
            "WHERE json_extract(m.value,'$.owner_id') IN (SELECT value FROM json_each(?))))"
        )
        args.append(json.dumps(query.mode_owners))
    if query.tree_of:
        conditions.append(f"s.session_id IN ({tree_members_sql(query.from_catalog)})")
        args.append(query.tree_of)
    for column, value in (
        ("s.archived", query.archived),
        ("s.root_session_id", query.root_session_id),
        ("s.workspace", query.workspace),
        ("s.namespace", query.namespace),
        ("s.model_route", query.model),
        ("s.pinned", query.pinned),
        ("s.session_id", query.session_id),
    ):
        if value is not None:
            conditions.append(column + "=?")
            args.append(value)
    for tag in query.tags:
        conditions.append("""EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(s.tags_json)
                            THEN s.tags_json END) WHERE value=?)""")
        args.append(tag)
    if query.statuses:
        conditions.append(_STATUS + " IN (" + ",".join("?" for _ in query.statuses) + ")")
        args.extend(query.statuses)
    if query.text and (needle := query.text.strip()):
        fields = ("s.title", "s.workspace", "s.model_route", "s.tags_json", _PREVIEW)
        conditions.append("(" + " OR ".join(f"instr(lower({f}),lower(?))" for f in fields) + ")")
        args.extend([needle] * len(fields))
    order = {
        "pinned": "s.pinned DESC,s.last_activity_at DESC,s.session_id",
        "updated_desc": "s.last_activity_at DESC,s.session_id DESC",
        "created_desc": "s.created_at DESC,s.session_id DESC",
        "title": "s.title COLLATE NOCASE,s.session_id",
    }[query.sort]
    where = " AND ".join(conditions) or "1"
    sql = (
        f"SELECT s.*,{LINEAGE_COLUMNS},r.run_id AS recent_id,"
        f"{_STATUS} AS catalog_status,{_PREVIEW} AS preview,"
        "(SELECT count(*) FROM messages WHERE session_id=s.session_id) AS message_count,"
        "(SELECT count(*) FROM runs WHERE session_id=s.session_id) AS run_count,"
        "(SELECT count(*) FROM session_resources WHERE session_id=s.session_id) AS resource_count "
        f"FROM {source} LEFT JOIN "
        "messages m ON m.session_id=s.session_id "
        "AND m.message_id=s.last_message_id "
        "LEFT JOIN runs r ON r.rowid=(SELECT rowid FROM runs WHERE session_id=s.session_id "
        "ORDER BY rowid DESC LIMIT 1) "
        f"WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?"
    )
    params = (*args, query.limit, query.offset)
    try:
        rows = db.execute(sql, params).fetchall()
    except sqlite3.OperationalError as error:
        if "decode to UTF-8" not in str(error):
            raise
        factory = db.text_factory
        db.text_factory = _catalog_text
        try:
            rows = db.execute(sql, params).fetchall()
        finally:
            db.text_factory = factory
    return [_entry(row) for row in rows]


def _catalog_text(raw: bytes) -> str | bytes:
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


def _entry(row: sqlite3.Row) -> CatalogEntry:
    try:
        if bad := next((name for name in row.keys() if isinstance(row[name], bytes)), None):
            raise ValueError(f"Unreadable text in {bad}")
        preview = " ".join(row["preview"].split())
        return SessionSummary(
            row["session_id"],
            row["title"],
            bool(row["pinned"]),
            row["status"],
            datetime.fromisoformat(row["last_activity_at"]),
            meta(row),
            ui(row),
            datetime.fromisoformat(row["updated_at"]),
            row["catalog_status"],
            row["active_run_id"],
            row["recent_id"],
            preview[:159].rstrip() + "…" if len(preview) > 160 else preview,
            row["message_count"],
            row["run_count"],
            row["resource_count"],
            lineage(row),
        )
    except (TypeError, ValueError) as error:
        return SessionCatalogIssue(
            row["session_id"],
            row["title"] if isinstance(row["title"], str) else row["session_id"],
            str(error),
            row["kind"] if row["kind"] in ("primary", "subagent") else None,
            row["root_session_id"] if isinstance(row["root_session_id"], str) else None,
            row["namespace"] if isinstance(row["namespace"], str) else None,
            bool(row["archived"]),
        )

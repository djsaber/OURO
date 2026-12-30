"""Snapshot target history and active receiver evidence under the same SQLite transaction."""

import json
import sqlite3
from collections.abc import Iterator
from itertools import chain

from ouro.kernel.exchange import SessionWindow, Watermarks, exchanges, watermarks
from ouro.kernel.host_tools import READ_SESSION
from ouro.kernel.message import MessageRecord
from ouro.kernel.session import SessionDetail

from . import records


def shared_prefix(db: sqlite3.Connection, reader: SessionDetail, target_id: str) -> Watermarks:
    """Use the last surviving copy, even after a partial fork or receiver edit."""
    lineage = reader.lineage
    if not lineage or not lineage.source_seq:
        return Watermarks()
    direct = lineage.source_id == target_id
    if (
        not direct
        and not db.execute(
            "WITH RECURSIVE ancestors(id) AS (SELECT ? UNION SELECT l.source_id "
            "FROM ancestors a JOIN session_lineage l ON l.session_id=a.id) "
            # A deleted intermediate branch may still have surviving origin copies.
            "SELECT 1 FROM ancestors a LEFT JOIN sessions s ON s.session_id=a.id "
            "WHERE a.id=? OR s.session_id IS NULL",
            (lineage.source_id, target_id),
        ).fetchone()
    ):
        return Watermarks()
    rows = db.execute(
        "SELECT original.seq FROM messages copy LEFT JOIN messages original "
        "ON original.session_id=? AND original.message_id=json_extract(copy.meta_json, ?) "
        "WHERE copy.session_id=? AND copy.seq<=? "
        "AND json_extract(copy.meta_json,'$.source_message_id') IS NOT NULL "
        "AND (? OR json_extract(copy.meta_json,'$.origin.session_id')=?) "
        "ORDER BY copy.seq DESC",
        (
            target_id,
            "$.source_message_id" if direct else "$.origin.message_id",
            reader.meta.session_id,
            lineage.source_seq,
            direct,
            target_id,
        ),
    )
    revised = False
    for (seq,) in rows:
        if seq is not None:
            return Watermarks(seq, seq, revised, revised)
        revised = True
    return Watermarks(revised=revised, notice_revised=revised)


def _marks(
    db: sqlite3.Connection, reader: SessionDetail, target: str, program: tuple[str, str, str] | None
) -> Watermarks:
    sid = reader.meta.session_id
    rows = db.execute(
        "SELECT json_extract(meta_json,'$.session_observations') FROM messages "
        "WHERE session_id=? AND seq>COALESCE((SELECT m.seq FROM compactions c JOIN messages m "
        "ON m.session_id=c.session_id AND m.message_id=c.through_message_id "
        "WHERE c.compaction_id=?),0) "
        "AND role IN ('harness','tool_result') "
        "AND json_type(meta_json,'$.session_observations')='array' ORDER BY seq",
        (sid, reader.state.active_compaction_id),
    )
    evidence = [
        item for row in rows for item in json.loads(row[0]) if item.get("session_id") == target
    ]
    if program:
        steps = db.execute(
            "SELECT COALESCE(json_extract(c.interaction_json,'$._host.session_observation'),"
            "json_extract(o.result_json,'$.session_observation')) FROM tool_calls c "
            "JOIN tool_outcomes o USING(session_id,run_id,batch_id,tool_call_id,attempt) "
            "WHERE c.session_id=? AND c.run_id=? AND c.tool_name=? AND c.status='completed' "
            "AND o.is_error=0 AND json_extract(c.arguments_json,'$.session_id')=? "
            "AND json_extract(c.interaction_json,'$._host.submission_id')=? "
            "AND json_extract(c.interaction_json,'$._host.parent_call_id')=? ORDER BY c.seq",
            (sid, program[0], READ_SESSION, target, *program[1:]),
        )
        evidence.extend(json.loads(row[0]) for row in steps if row[0])
    baseline = shared_prefix(db, reader, target)
    if not evidence:
        return baseline
    anchors = dict(
        db.execute(
            "SELECT seq,message_id FROM messages WHERE session_id=? AND seq IN "
            "(SELECT value FROM json_each(?))",
            (target, json.dumps([e.get("through_seq") for e in evidence])),
        )
    )
    return watermarks(target, evidence, lambda seq, mid: anchors.get(seq) == mid, baseline)


PUBLIC_MESSAGES = """role IN ('user','assistant','tool_result')
 AND NOT coalesce(json_extract(meta_json,'$.incomplete'),0)
 AND coalesce(json_extract(meta_json,'$.session_input_source'),'') NOT IN ('plugin','host')"""

# A canonical receipt has a single block. Keep its pairing key and status, never its output.
_BRIEF = """CASE WHEN role='tool_result' THEN json_remove(content_json,'$[0].result')
 ELSE content_json END"""
_KEYS = """CASE WHEN role='assistant' AND content_json IS NOT NULL THEN (
 SELECT json_group_array(json_object('type','tool_call','tool_call_id',
 json_extract(value,'$.tool_call_id')))
 FROM json_each(content_json) WHERE json_extract(value,'$.type')='tool_call')
 WHEN role='tool_result' THEN json_remove(content_json,'$[0].result') END"""


def _messages(
    db: sqlite3.Connection,
    sid: str,
    after: int,
    *,
    through: int | None = None,
    reverse: bool = False,
    full: bool = False,
    keys: bool = False,
) -> Iterator[MessageRecord]:
    text = "NULL" if keys else "text_content"
    content = _KEYS if keys else "content_json" if full else _BRIEF
    upper = "AND seq<=?" if through is not None else ""
    order = "DESC" if reverse else "ASC"
    rows = db.execute(
        f"SELECT role,message_id,seq,run_id,turn_id,input_id,{text},{content} "
        f"FROM messages WHERE session_id=? AND seq>? {upper} AND {PUBLIC_MESSAGES} "
        f"ORDER BY seq {order}",
        (sid, after, through) if through is not None else (sid, after),
    )
    for role, mid, seq, run, turn, iid, body, blocks in rows:
        yield MessageRecord(
            role, json.loads(blocks) if blocks else body or "", mid, seq, run, turn, input_id=iid
        )


def _reverse(messages: Iterator[MessageRecord]) -> Iterator[tuple[MessageRecord, ...]]:
    """Reassemble receipts in request order and discard an unfinished trailing call."""
    receipts = []
    for msg in messages:
        if msg.role == "tool_result":
            receipts.append(msg)
        else:
            yield from exchanges(chain((msg,), reversed(receipts)))
            receipts.clear()


def _own_start(db: sqlite3.Connection, target: SessionDetail) -> int:
    """Copied rows form a prefix, possibly shortened by filtering or truncation."""
    if not target.side_owner or not target.lineage:
        return 0
    low, high = 0, target.lineage.source_seq
    probe = high
    while low < high:
        row = db.execute(
            "SELECT json_extract(meta_json,'$.source_message_id') FROM messages "
            "WHERE session_id=? AND seq=?",
            (target.meta.session_id, probe),
        ).fetchone()
        if row and row[0]:
            low = probe
        else:
            high = probe - 1
        probe = (low + high + 1) // 2
    return low


def session_window(
    db: sqlite3.Connection,
    reader: SessionDetail,
    target_id: str,
    *,
    program: tuple[str, str, str] | None = None,
    start_seq: int | None = None,
    end_seq: int | None = None,
    full: bool = False,
    notice: bool = False,
    preview: bool = False,
) -> SessionWindow:
    target = records.snapshot(db, target_id)
    marks = _marks(db, reader, target_id, program)
    floor = _own_start(db, target)
    after = max(floor, marks.notified if notice else marks.delivered)
    contiguous = True
    if start_seq is not None or end_seq is not None:
        after = max(floor, (start_seq or 1) - 1)
        # A range may start in the middle of a multi-call exchange.
        first = db.execute(
            f"SELECT role FROM messages WHERE session_id=? AND seq>? AND {PUBLIC_MESSAGES} "
            "ORDER BY seq LIMIT 1",
            (target_id, after),
        ).fetchone()
        if first and first[0] == "tool_result":
            request = db.execute(
                f"SELECT seq FROM messages WHERE session_id=? AND seq>? AND seq<=? "
                f"AND {PUBLIC_MESSAGES} AND role<>'tool_result' ORDER BY seq DESC LIMIT 1",
                (target_id, floor, after),
            ).fetchone()
            if request:
                after = request[0] - 1
        if after > max(floor, marks.delivered):
            contiguous = not db.execute(
                f"SELECT 1 FROM messages WHERE session_id=? AND seq>? AND seq<=? "
                f"AND {PUBLIC_MESSAGES} AND role<>'tool_result' LIMIT 1",
                (target_id, max(floor, marks.delivered), after),
            ).fetchone()
    through = None
    if end_seq is not None:
        following = db.execute(
            f"SELECT seq FROM messages WHERE session_id=? AND seq>? AND {PUBLIC_MESSAGES} "
            "AND role<>'tool_result' ORDER BY seq LIMIT 1",
            (target_id, end_seq),
        ).fetchone()
        if following:
            through = following[0] - 1

    summary = None
    if preview and not notice and not after and target.state.active_compaction_id:
        row = db.execute(
            "SELECT m.seq,c.summary FROM compactions c JOIN messages m "
            "ON m.session_id=c.session_id AND m.message_id=c.through_message_id "
            "WHERE c.compaction_id=?",
            (target.state.active_compaction_id,),
        ).fetchone()
        if row:
            summary = (row[0], row[1])
    prefix: tuple[tuple[MessageRecord, ...], ...] = ()
    if notice or summary:
        cutoff = summary[0] if summary else None
        first_group = next(
            exchanges(_messages(db, target_id, after, through=cutoff, keys=True)), None
        )
        if first_group:
            last = next(
                _reverse(_messages(db, target_id, after, through=cutoff, keys=True, reverse=True))
            )
            prefix = ((first_group[0], last[-1]),)
        if notice:
            return SessionWindow(target, marks, prefix)
        if cutoff:
            after = cutoff

    groups = exchanges(_messages(db, target_id, after, through=through, full=full))
    tail = _reverse(_messages(db, target_id, after, reverse=True)) if preview else None
    return SessionWindow(target, marks, chain(prefix, groups), summary, contiguous, tail)

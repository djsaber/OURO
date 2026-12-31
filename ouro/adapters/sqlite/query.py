import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal, overload

from ouro.kernel.context import (
    CompactionRecord,
    LatestRequestView,
    ModelRequestHeader,
    RequestSettlement,
)
from ouro.kernel.exchange import SessionListing, SessionWindow
from ouro.kernel.message import MessagePage, ResourceRef, RunResult
from ouro.kernel.ports.storage import SessionBundle
from ouro.kernel.run import RunRecord
from ouro.kernel.session import (
    CatalogEntry,
    InputReceipt,
    QueuedInput,
    SessionDetail,
    SessionListQuery,
    SessionMeta,
    SessionSnapshot,
    SessionTreeMember,
    SessionTreeQuery,
)
from ouro.kernel.tool import ToolBatchView, ToolOutcomeRecord

from . import archive, catalog, records
from .database import Database, required
from .exchange import session_window
from .resources import resource_refs
from .tools import active_batch, load_calls
from .usage import usage_entry


class SessionQueries:
    def __init__(self, database: Database) -> None:
        self.db = database

    @overload
    def list_sessions(self, query: SessionListQuery) -> list[CatalogEntry]: ...
    @overload
    def list_sessions(self, query: SessionTreeQuery) -> list[SessionTreeMember]: ...

    def list_sessions(
        self, query: SessionListQuery | SessionTreeQuery
    ) -> list[CatalogEntry] | list[SessionTreeMember]:
        with self.db.transaction() as db:
            if isinstance(query, SessionTreeQuery):
                return [
                    SessionTreeMember(*row)
                    for row in db.execute(
                        "SELECT session_id,active_run_id,root_session_id,"
                        "(SELECT source_id FROM session_lineage l "
                        "WHERE l.session_id=sessions.session_id AND l.kind='side') FROM sessions "
                        "WHERE session_id IN ("
                        + catalog.tree_members_sql(query.from_catalog)
                        + ") ORDER BY session_id",
                        (query.session_id,),
                    )
                ]
            return catalog.list_sessions(db, query)

    def get_session(self, session_id: str) -> SessionDetail:
        with self.db.transaction() as db:
            return records.snapshot(db, session_id)

    def discover_sessions(
        self, reader: SessionSnapshot, scope: str, needle: str, limit: int, offset: int
    ) -> list[SessionListing]:
        with self.db.transaction() as db:
            return catalog.discover_sessions(db, reader, scope, needle, limit, offset)

    @contextmanager
    def session_window(
        self,
        reader_id: str,
        target_id: str,
        *,
        program: tuple[str, str, str] | None = None,
        start_seq: int | None = None,
        end_seq: int | None = None,
        full: bool = False,
    ) -> Iterator[SessionWindow]:
        """Read the lineage, active evidence and committed target tail in one snapshot."""
        with self.db.transaction() as db:
            yield session_window(
                db,
                records.snapshot(db, reader_id),
                target_id,
                program=program,
                start_seq=start_seq,
                end_seq=end_seq,
                full=full,
            )

    def list_messages(
        self,
        session_id: str,
        *,
        before_seq: int | None = None,
        after_seq: int | None = None,
        limit: int = 100,
        message_id: str | None = None,
    ) -> MessagePage:
        """Chronological records in each page; next_before_seq walks towards older history."""
        if after_seq is not None and (before_seq is not None or after_seq < 0):
            raise ValueError("invalid message cursor")
        if limit < 1:
            raise ValueError("message page limit must be positive")
        with self.db.transaction() as db:
            epoch = records.history_epoch(db, session_id)
            clause = "" if before_seq is None else " AND m.seq<?"
            args: list[str | int] = [session_id]
            if before_seq is not None:
                args.append(before_seq)
            if after_seq is not None:
                clause += " AND m.seq>?"
                args.append(after_seq)
            direction = "DESC" if after_seq is None else "ASC"
            if message_id is not None:
                clause += " AND m.message_id=?"
                args.append(message_id)
            rows = db.execute(
                f"SELECT {records.MESSAGE_COLUMNS} FROM messages m WHERE m.session_id=?"
                f"{clause} ORDER BY m.seq {direction} LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
            if after_seq is not None:
                page = tuple(records.message(r) for r in rows[:limit])
                return MessagePage(page, None, epoch, page[-1].seq if len(rows) > limit else None)
            page = tuple(records.message(r) for r in reversed(rows[:limit]))
            return MessagePage(page, page[0].seq if len(rows) > limit else None, epoch)

    def has_mode_context(self, session_id: str, stamp: str) -> bool:
        with self.db.transaction() as db:
            return (
                db.execute(
                    "SELECT 1 FROM messages WHERE session_id=? "
                    "AND json_extract(meta_json,'$.mode_context')=? ORDER BY seq DESC LIMIT 1",
                    (session_id, stamp),
                ).fetchone()
                is not None
            )

    def compaction_boundary(self, session_id: str, compaction_id: str) -> tuple[int, str]:
        with self.db.transaction() as db:
            row = required(
                db.execute(
                    "SELECT m.seq,c.summary FROM compactions c JOIN messages m "
                    "ON m.session_id=c.session_id AND m.message_id=c.through_message_id "
                    "WHERE c.session_id=? AND c.compaction_id=?",
                    (session_id, compaction_id),
                ).fetchone(),
                compaction_id,
            )
            return row[0], row[1]

    def list_queued_inputs(self, session_id: str) -> list[QueuedInput]:
        with self.db.transaction() as db:
            records.session_row(db, session_id)
            return [
                records.queued(r)
                for r in db.execute(
                    "SELECT * FROM queued_inputs WHERE session_id=? AND status='pending' "
                    "ORDER BY seq",
                    (session_id,),
                )
            ]

    def input_receipt(self, session_id: str, input_id: str) -> InputReceipt:
        with self.db.transaction() as db:
            row = required(
                db.execute(
                    "SELECT status, consumed_by_run_id FROM queued_inputs "
                    "WHERE session_id=? AND input_id=?",
                    (session_id, input_id),
                ).fetchone(),
                input_id,
            )
            return InputReceipt(input_id, row["status"], row["consumed_by_run_id"])

    def run_result(self, session_id: str, run_id: str) -> RunResult:
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT message_id FROM messages WHERE session_id=? AND run_id=? "
                "AND role='assistant' AND input_id IS NULL AND "
                "COALESCE(json_extract(meta_json,'$.incomplete'),0)=0 ORDER BY seq DESC LIMIT 1",
                (session_id, run_id),
            ).fetchone()
            refs = db.execute(
                "SELECT mr.resource_id FROM messages m JOIN message_resources mr "
                "USING(session_id,message_id) WHERE m.session_id=? AND m.run_id=? AND "
                "m.role IN ('assistant','tool_result') AND m.input_id IS NULL "
                "ORDER BY m.seq,mr.position",
                (session_id, run_id),
            )
            return RunResult(
                row[0] if row else None,
                tuple(dict.fromkeys(r[0] for r in refs)),
                db.execute(
                    "SELECT 1 FROM tool_outcomes WHERE session_id=? AND run_id=? "
                    "AND is_error=1 LIMIT 1",
                    (session_id, run_id),
                ).fetchone()
                is not None,
            )

    def list_runs(self, session_id: str, run_ids: set[str]) -> list[RunRecord]:
        if not run_ids:
            return []
        with self.db.transaction() as db:
            return [
                records.run_record(row)
                for row in db.execute(
                    "SELECT * FROM runs WHERE session_id=? AND run_id IN (SELECT value FROM "
                    "json_each(?))",
                    (session_id, json.dumps(list(run_ids))),
                )
            ]

    @overload
    def get_run(self, session_id: str, run_id: str) -> RunRecord: ...
    @overload
    def get_run(self, session_id: str) -> RunRecord | None: ...

    def get_run(self, session_id: str, run_id: str | None = None) -> RunRecord | None:
        with self.db.transaction() as db:
            if run_id is None:
                row = records.latest_agent_run(db, session_id)
                return records.run_record(row) if row else None
            return records.get_run(db, session_id, run_id)

    def list_calls(
        self, session_id: str, run_id: str, submission_id: str, *, parent_call_id: str | None = None
    ) -> ToolBatchView:
        with self.db.transaction() as db:
            return load_calls(
                db, session_id, run_id, submission_id=submission_id, parent_call_id=parent_call_id
            )

    def outcome_resources(
        self, session_id: str, run_id: str, outcome: ToolOutcomeRecord
    ) -> dict[str, ResourceRef]:
        with self.db.transaction() as db:
            rows = db.execute(
                "SELECT resource_id,name,media_type,created_at,internal FROM outcome_resources "
                "JOIN session_resources USING(session_id,resource_id) "
                "WHERE (session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
                (session_id, run_id, *outcome.key),
            )
            refs = resource_refs(self.db.home / "resources", session_id, rows)
            return {ref.resource_id: ref for ref in refs}

    def get_active_tool_batch(
        self, session_id: str, run_id: str, *, include_outcomes: bool = True
    ) -> ToolBatchView | None:
        with self.db.transaction() as db:
            return active_batch(db, session_id, run_id, include_outcomes=include_outcomes)

    def get_latest_request(
        self, session_id: str, *, include_messages: bool = False
    ) -> LatestRequestView | None:
        return self._latest_request(session_id, "content" if include_messages else "header")

    def get_latest_request_status(self, session_id: str) -> LatestRequestView | None:
        return self._latest_request(session_id, "status")

    def _latest_request(
        self, session_id: str, view: Literal["status", "header", "content"]
    ) -> LatestRequestView | None:
        with self.db.transaction() as db:
            epoch = records.history_epoch(db, session_id)
            context_sql = (
                "json_remove(context_json,'$.manifest')" if view == "status" else "context_json"
            )
            r = db.execute(
                "SELECT run_id,request_id,model_route,created_at,settled_at,interrupted,"
                f"response_id,{context_sql} AS context_json FROM request_snapshots "
                "WHERE session_id=? AND history_epoch=? "
                "ORDER BY rowid DESC LIMIT 1",
                (session_id, epoch),
            ).fetchone()
            if r is None:
                return None
            context = json.loads(r["context_json"])
            measured = db.execute(
                "SELECT * FROM usage_entries WHERE run_id=? AND request_id=? "
                "AND purpose=COALESCE(?,'agent')",
                (r["run_id"], r["request_id"], context.get("purpose")),
            ).fetchone()
            # Drive indexed lookups from the manifest, never scan it once per message.
            # Old entries and projected blocks name one message. Literals have no ID.
            messages = (
                tuple(
                    records.message(row)
                    for row in db.execute(
                        f"""SELECT {records.MESSAGE_COLUMNS}
                        FROM json_each(?, '$.manifest.messages') item
                        CROSS JOIN messages a ON a.session_id=?
                            AND a.message_id=json_extract(item.value,'$.message_id')
                        CROSS JOIN messages b ON b.session_id=a.session_id
                            AND b.message_id=COALESCE(
                                json_extract(item.value,'$.through_message_id'),a.message_id)
                        CROSS JOIN messages m ON m.session_id=a.session_id
                            AND m.seq BETWEEN a.seq AND b.seq
                        ORDER BY item.key,m.seq""",
                        (r["context_json"], session_id),
                    )
                )
                if view == "content" and "manifest" in context
                else ()
            )
            return LatestRequestView(
                r["run_id"],
                ModelRequestHeader(
                    r["request_id"],
                    r["model_route"],
                    context,
                    datetime.fromisoformat(r["created_at"]),
                    usage_entry(measured) if measured else None,
                ),
                messages,
                RequestSettlement(
                    r["request_id"],
                    None,
                    r["response_id"],
                    bool(r["interrupted"]),
                    datetime.fromisoformat(r["settled_at"]),
                )
                if r["settled_at"]
                else None,
            )

    def list_compactions(self, session_id: str) -> list[CompactionRecord]:
        with self.db.transaction() as db:
            records.session_row(db, session_id)
            return [
                records.compaction(r)
                for r in db.execute(
                    "SELECT * FROM compactions WHERE session_id=? ORDER BY rowid", (session_id,)
                )
            ]

    def export_session_bundle(self, session_id: str) -> SessionBundle:
        return archive.export_bundle(self.db, session_id)

    def import_session_bundle(self, bundle: SessionBundle) -> SessionMeta:
        return archive.import_bundle(self.db, bundle)

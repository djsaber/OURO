import json
import sqlite3
from dataclasses import fields
from datetime import datetime

from ouro.kernel.errors import ConflictError
from ouro.kernel.usage import (
    BilledUsage,
    RunConsumption,
    UsageAuditEvent,
    UsageBreakdown,
    UsageCorrection,
    UsageDimension,
    UsageEntry,
    UsagePage,
    UsageQuery,
    UsageReport,
    UsageSelection,
    UsageSummary,
)
from ouro.kernel.values import new_id, now

from .database import Database, required, stamp

_TOTALS = (
    "COUNT(*),COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0),"
    "SUM(cost_microusd),COUNT(cost_microusd),"
    "COALESCE(SUM(cache_read_tokens),0),COALESCE(SUM(cache_write_tokens),0)"
)


_RAW_COLUMNS = (
    "request_id,session_id,root_session_id,run_id,provider,model,purpose,owner_id,"
    "input_tokens,output_tokens,cost_microusd,endpoint_id,workspace,billing_mode,"
    "cache_read_tokens,cache_write_tokens,run_kind"
)


def insert_usage(db: sqlite3.Connection, e: UsageEntry) -> None:
    values = (
        e.request_id,
        e.session_id,
        e.root_session_id,
        e.run_id,
        e.provider,
        e.model,
        e.purpose,
        e.owner_id,
        e.input_tokens,
        e.output_tokens,
        e.cost_microusd,
        e.endpoint_id,
        e.workspace,
        e.billing_mode,
        e.cache_read_tokens,
        e.cache_write_tokens,
        e.run_kind,
    )
    entry_id = new_id("use")
    inserted = db.execute(
        f"INSERT INTO usage_entries({_RAW_COLUMNS},occurred_at,entry_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (*values, stamp(e.occurred_at), entry_id),
    )
    if not inserted.rowcount:
        old = db.execute(
            f"SELECT {_RAW_COLUMNS} FROM usage_entries WHERE request_id=? AND purpose=? "
            "AND COALESCE(run_id,owner_id)=? AND provider=? AND model=? "
            "AND COALESCE(endpoint_id,'')=?",
            (
                e.request_id,
                e.purpose,
                e.run_id or e.owner_id,
                e.provider,
                e.model,
                e.endpoint_id or "",
            ),
        ).fetchone()
        if old is None or tuple(old) != values:
            raise ConflictError("usage conflicts with original request")
    else:
        db.execute(
            "INSERT INTO usage_audit(event_type,entry_id,at,revision) VALUES ('record',?,?,1)",
            (entry_id, stamp(now())),
        )


_DIMENSIONS = {
    "date": "substr(occurred_at,1,10)",
    "provider": "provider",
    "endpoint": "endpoint_id",
    "model": "model",
    "workspace": "workspace",
    "session": "session_id",
    "run": "run_id",
    "purpose": "purpose",
    "plugin": "owner_id",
    "billing_mode": "billing_mode",
}
_MEASURES = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_microusd",
)
_ENTRY_FIELDS = tuple(f.name for f in fields(UsageEntry))


def _where(selection: UsageSelection) -> tuple[str, list[str]]:
    clauses, args = [], []
    for condition, value in (("occurred_at>=?", selection.start), ("occurred_at<?", selection.end)):
        if value:
            clauses.append(condition)
            args.append(stamp(value))
    for key, values in selection.matches.items():
        if values:
            clauses.append(f"{_DIMENSIONS[key]} IN ({','.join('?' for _ in values)})")
            args.extend(values)
    return " AND ".join(clauses) or "1", args


def _totals(row: sqlite3.Row | tuple) -> UsageSummary:
    requests, inputs, outputs, cost, priced, reads, writes, modes = row
    return UsageSummary(
        requests,
        inputs,
        outputs,
        cost,
        priced,
        reads,
        writes,
        tuple(sorted(modes.split(","))) if modes else (),
    )


def _bill(row: sqlite3.Row) -> BilledUsage:
    at = row["modified_at"]
    return BilledUsage(
        row["entry_id"],
        usage_entry(row),
        row["revision"],
        datetime.fromisoformat(at) if at else None,
        row["note"],
    )


def usage_entry(row: sqlite3.Row) -> UsageEntry:
    data = {key: row[key] for key in _ENTRY_FIELDS}
    data["occurred_at"] = datetime.fromisoformat(data["occurred_at"])
    return UsageEntry(**data)


def _limit(limit: int) -> None:
    if not 1 <= limit <= 10000:
        raise ValueError("usage query limit must be between 1 and 10000")


class UsageLedger:
    def __init__(self, database: Database) -> None:
        self.db = database

    def tree_consumption(self, parent_run_id: str, *, tokens: bool) -> RunConsumption:
        family = """WITH family AS (
            SELECT run_id, checkpoint_json FROM runs WHERE run_id=?
            UNION ALL
            SELECT r.run_id,r.checkpoint_json FROM runs r JOIN delegations d
            ON r.session_id=d.child_session_id WHERE d.parent_run_id=?
        ) """
        with self.db.transaction() as db:
            args = (parent_run_id, parent_run_id)
            rounds = db.execute(
                family
                + "SELECT COALESCE(SUM(json_extract(checkpoint_json,'$.rounds')),0) FROM family",
                args,
            ).fetchone()[0]
            if not tokens:
                return RunConsumption(rounds, 0, 0, True)
            known, inputs, outputs = db.execute(
                family
                + """
                SELECT COALESCE(MIN(reports >= expected),1),
                       COALESCE(SUM(inputs),0),COALESCE(SUM(outputs),0)
                FROM (
                    SELECT f.run_id,
                        COALESCE(json_extract(f.checkpoint_json,'$.rounds'),0) AS expected,
                        COUNT(DISTINCT CASE WHEN u.purpose='agent' THEN u.request_id END)
                            AS reports,
                           SUM(u.input_tokens) AS inputs, SUM(u.output_tokens) AS outputs
                    FROM family f LEFT JOIN usage_entries u USING(run_id) GROUP BY f.run_id
                )
            """,
                args,
            ).fetchone()
            return RunConsumption(rounds, inputs, outputs, bool(known))

    def record_usage(self, entry: UsageEntry) -> None:
        with self.db.transaction(write=True) as db:
            insert_usage(db, entry)

    def query_run_usage(self, run_id: str) -> UsageSummary:
        with self.db.transaction() as db:
            return UsageSummary(
                *db.execute(
                    f"SELECT {_TOTALS} FROM usage_entries WHERE run_id=?", (run_id,)
                ).fetchone()
            )

    def query_session_tree_usage(self, root_session_id: str) -> UsageSummary:
        with self.db.transaction() as db:
            return UsageSummary(
                *db.execute(
                    f"SELECT {_TOTALS} FROM usage_entries WHERE root_session_id=?",
                    (root_session_id,),
                ).fetchone()
            )

    def bound_tokens(self, session_id: str, binding: str) -> int | None:
        with self.db.transaction() as db:
            return db.execute(
                "SELECT CASE WHEN COUNT(*)=COUNT(u.request_id) THEN "
                "COALESCE(SUM(input_tokens+output_tokens),0) END FROM usage_bindings "
                "LEFT JOIN usage_entries u USING(session_id,request_id) "
                "WHERE session_id=? AND binding=?",
                (session_id, binding),
            ).fetchone()[0]

    def query_period_usage(self, query: UsageQuery) -> UsageReport:
        selection = UsageSelection(
            query.start, query.end, {"provider": (query.provider,)} if query.provider else {}
        )
        if query.group_by == "date":
            report = self.summarize(selection, ("date",))
            return UsageReport(
                report.totals, by_day={str(k[0]): v for k, v in report.groups.items()}
            )
        report = self.summarize(selection, ("provider", "model"))
        return UsageReport(
            report.totals, {(str(p), str(m)): v for (p, m), v in report.groups.items()}
        )

    def summarize(
        self, selection: UsageSelection, group_by: tuple[UsageDimension, ...]
    ) -> UsageBreakdown:
        where, args = _where(selection)
        dimensions = ",".join(_DIMENSIONS[key] for key in group_by)
        measures = _TOTALS + ",GROUP_CONCAT(DISTINCT billing_mode)"
        source = " FROM billed_usage WHERE " + where
        with self.db.transaction() as db:
            if not dimensions:
                totals = _totals(db.execute(f"SELECT {measures}{source}", args).fetchone())
                return UsageBreakdown(totals)
            rows = db.execute(
                f"SELECT {dimensions},{measures}{source} "
                f"GROUP BY {dimensions} ORDER BY {dimensions}",
                args,
            )
            groups = {tuple(row[: len(group_by)]): _totals(row[len(group_by) :]) for row in rows}
        return UsageBreakdown(UsageSummary.combine(groups.values()), groups)

    def list_entries(
        self, selection: UsageSelection, limit: int, before: tuple[datetime, str] | None
    ) -> UsagePage[BilledUsage, tuple[datetime, str]]:
        _limit(limit)
        where, args = _where(selection)
        with self.db.transaction() as db:
            count = db.execute(f"SELECT count(*) FROM billed_usage WHERE {where}", args).fetchone()[
                0
            ]
            if before:
                where += " AND (occurred_at,entry_id)<(?,?)"
                args.extend((stamp(before[0]), before[1]))
            rows = db.execute(
                f"SELECT * FROM billed_usage WHERE {where} "
                "ORDER BY occurred_at DESC,entry_id DESC LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
        items = tuple(_bill(row) for row in rows[:limit])
        cursor = (items[-1].entry.occurred_at, items[-1].entry_id) if len(rows) > limit else None
        return UsagePage(items, count, cursor)

    def get_entry(self, entry_id: str) -> BilledUsage:
        with self.db.transaction() as db:
            return _bill(
                required(
                    db.execute(
                        "SELECT * FROM billed_usage WHERE entry_id=?", (entry_id,)
                    ).fetchone(),
                    entry_id,
                )
            )

    def correct(self, entry_id: str, correction: UsageCorrection) -> BilledUsage:
        with self.db.transaction(write=True) as db:
            row = required(
                db.execute("SELECT * FROM billed_usage WHERE entry_id=?", (entry_id,)).fetchone(),
                entry_id,
            )
            at = now()
            updated = correction.apply(_bill(row), at)
            sequence = db.execute(
                "INSERT INTO usage_audit(event_type,entry_id,at,note,revision,"
                + ",".join(_MEASURES)
                + ") VALUES ('replace',?,?,?,?,?,?,?,?,?)",
                (
                    entry_id,
                    stamp(at),
                    updated.note,
                    updated.revision,
                    *(getattr(updated.entry, k) for k in _MEASURES),
                ),
            ).lastrowid
            db.execute(
                "INSERT OR REPLACE INTO usage_adjustments VALUES (?,?)", (entry_id, sequence)
            )
        return updated

    def reset(self, selection: UsageSelection, note: str) -> UsageSummary:
        if not note.strip():
            raise ValueError("a reset note is required")
        where, args = _where(selection)
        source = " FROM billed_usage WHERE " + where
        criteria = {
            "start": stamp(selection.start) if selection.start else None,
            "end": stamp(selection.end) if selection.end else None,
            "matches": selection.matches,
        }
        with self.db.transaction(write=True) as db:
            totals = _totals(
                db.execute(
                    f"SELECT {_TOTALS},GROUP_CONCAT(DISTINCT billing_mode){source}", args
                ).fetchone()
            )
            sequence = db.execute(
                "INSERT INTO usage_audit(event_type,at,note,selection_json) VALUES ('reset',?,?,?)",
                (stamp(now()), note.strip(), json.dumps(criteria)),
            ).lastrowid
            db.execute(
                "INSERT OR REPLACE INTO usage_adjustments SELECT entry_id,?" + source,
                (sequence, *args),
            )
            return totals

    def audit(self, limit: int, before: int | None) -> UsagePage[UsageAuditEvent, int]:
        _limit(limit)
        if before is not None and before < 1:
            raise ValueError("usage audit cursor must be positive")
        with self.db.transaction() as db:
            count = db.execute("SELECT count(*) FROM usage_audit").fetchone()[0]
            columns = ",".join(
                f"CASE WHEN a.event_type='replace' THEN a.{key} ELSE u.{key} END AS {key}"
                if key in _MEASURES
                else f"u.{key}"
                for key in _ENTRY_FIELDS
            )
            rows = db.execute(
                "SELECT a.sequence,a.event_type,a.entry_id,a.at,a.note,a.revision,"
                f"a.selection_json,{columns} FROM usage_audit a "
                "LEFT JOIN usage_entries u ON a.entry_id=u.entry_id "
                + ("WHERE sequence<? " if before else "")
                + "ORDER BY sequence DESC LIMIT ?",
                ((before, limit + 1) if before else (limit + 1,)),
            ).fetchall()
            events = []
            for row in rows[:limit]:
                entry, selection = None, None
                if row["event_type"] == "reset":
                    data = json.loads(row["selection_json"])
                    selection = UsageSelection(
                        datetime.fromisoformat(data["start"]) if data["start"] else None,
                        datetime.fromisoformat(data["end"]) if data["end"] else None,
                        {key: tuple(values) for key, values in data["matches"].items()},
                    )
                else:
                    changed = row["event_type"] == "replace"
                    entry = BilledUsage(
                        row["entry_id"],
                        usage_entry(row),
                        row["revision"],
                        datetime.fromisoformat(row["at"]) if changed else None,
                        row["note"],
                    )
                events.append(
                    UsageAuditEvent(
                        row["sequence"],
                        row["event_type"],
                        datetime.fromisoformat(row["at"]),
                        row["note"],
                        entry,
                        selection,
                    )
                )
        return UsagePage(tuple(events), count, events[-1].sequence if len(rows) > limit else None)

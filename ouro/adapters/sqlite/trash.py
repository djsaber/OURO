"""Publish native session facts and their owned media in one tree recovery record."""

from contextlib import ExitStack

from ouro.kernel.errors import ConflictError, TreeMembershipChanged
from ouro.kernel.session import TrashedTree
from ouro.kernel.values import new_id, now

from .archive import _TABLES
from .catalog import tree_members_sql
from .database import Database, encode, required, stamp
from .resources import session_directory


def _text(raw: bytes) -> str | dict[str, str]:
    try:
        return raw.decode("utf8")
    except UnicodeDecodeError:
        return {"text_hex": raw.hex()}


def publish(
    database: Database, session_id: str, confirmed: tuple[str, ...], *, from_catalog: bool
) -> TrashedTree:
    identity = new_id("trash")
    directory = database.home / "trash" / "sessions" / identity
    with ExitStack() as rollback:
        with database.transaction(write=True, durable=True) as db:
            selected = required(
                db.execute(
                    "SELECT root_session_id FROM sessions WHERE session_id=?", (session_id,)
                ).fetchone(),
                session_id,
            )
            root = session_id if from_catalog else selected["root_session_id"]
            members = tuple(
                sorted(row[0] for row in db.execute(tree_members_sql(from_catalog), (session_id,)))
            )
            if root not in members:
                root = session_id
            if members != tuple(sorted(confirmed)):
                raise TreeMembershipChanged("Session tree changed. Review its current members.")
            scope = (encode(members),)
            selection = " IN (SELECT value FROM json_each(?))"
            if db.execute(
                "SELECT 1 FROM sessions WHERE active_run_id IS NOT NULL AND session_id" + selection,
                scope,
            ).fetchone():
                raise ConflictError("session tree has active runs")
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.execute("INSERT INTO trash_trees VALUES (?,?,?)", (identity, root, stamp(now())))
            media = directory / "resources"
            for sid in members:
                source = session_directory(database.home / "resources", sid)
                if not source.exists():
                    continue
                if not media.exists():
                    media.mkdir(parents=True)
                    rollback.callback(directory.rmdir)
                    rollback.callback(media.rmdir)
                target = source.rename(media / sid)
                rollback.callback(target.rename, source)
            db.execute("DELETE FROM prepared_resources WHERE session_id" + selection, scope)
            previous_factory = db.text_factory
            db.text_factory = _text
            try:
                for table in reversed(_TABLES):
                    key = "parent_session_id" if table == "delegations" else "session_id"
                    where = f"{key}{selection}"
                    args: tuple[str, ...] = scope
                    if table == "delegations":
                        where += f" OR child_session_id{selection}"
                        args += scope
                    rows = db.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY rowid", args)
                    db.executemany(
                        "INSERT INTO trash_records VALUES (?,?,?,?)",
                        (
                            (
                                identity,
                                table,
                                index,
                                encode(
                                    {
                                        k: {"blob_hex": v.hex()} if isinstance(v, bytes) else v
                                        for k, v in dict(row).items()
                                    }
                                ),
                            )
                            for index, row in enumerate(rows)
                        ),
                    )
                    db.execute(f"DELETE FROM {table} WHERE {where}", args)
            finally:
                db.text_factory = previous_factory
        rollback.pop_all()
    return TrashedTree(identity, root, members)

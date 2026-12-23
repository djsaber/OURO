"""Publish native session facts and their owned media in one tree recovery record."""

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ouro.kernel.errors import ConflictError, TreeMembershipChanged
from ouro.kernel.session import TrashedTree
from ouro.kernel.values import new_id, now

from .archive import _TABLES, discard_backup
from .catalog import tree_members_sql
from .database import Database, encode, required, stamp
from .resources import session_directory

_CHUNK_TARGET_BYTES = 128 * 1024


def _text(raw: bytes) -> str | dict[str, str]:
    try:
        return raw.decode("utf8")
    except UnicodeDecodeError:
        return {"text_hex": raw.hex()}


def _encode_chunks(rows: Iterable[sqlite3.Row]) -> Iterator[str]:
    batch: list[str] = []
    # The opening bracket plus one comma or closing bracket per row.
    size = 1
    for row in rows:
        item = encode(
            {k: {"blob_hex": v.hex()} if isinstance(v, bytes) else v for k, v in dict(row).items()}
        )
        item_bytes = len(item.encode("utf8"))
        if batch and size + item_bytes + 1 > _CHUNK_TARGET_BYTES:
            yield "[" + ",".join(batch) + "]"
            batch = []
            size = 1
        if item_bytes + 2 > _CHUNK_TARGET_BYTES:
            yield "[" + item + "]"
            continue
        batch.append(item)
        size += item_bytes + 1
    if batch:
        yield "[" + ",".join(batch) + "]"


def iter_trashed_rows(
    db: sqlite3.Connection, trash_id: str, table_name: str | None = None
) -> Iterator[tuple[str, dict[str, Any]]]:
    where = "trash_id=?" + (" AND table_name=?" if table_name is not None else "")
    args: tuple[str, ...] = (trash_id,) if table_name is None else (trash_id, table_name)
    for table, payload in db.execute(
        f"SELECT table_name,records_json FROM trash_records WHERE {where} "
        "ORDER BY table_name,position",
        args,
    ):
        for record in json.loads(payload):
            yield table, record


def recover(database: Database) -> None:
    """Restore directories moved by an interrupted trash or replacement transaction."""
    trash = database.home / "trash" / "sessions"
    if not trash.exists():
        return
    with database.transaction() as db:
        committed = {row[0] for row in db.execute("SELECT trash_id FROM trash_trees")}
    for identity in committed:
        if re.fullmatch("replace_[0-9a-f]{32}", identity):
            discard_backup(database, trash / identity)
    for folder in trash.iterdir():
        if folder.name in committed or not re.fullmatch(
            "(trash|replace)_[0-9a-f]{32}", folder.name
        ):
            continue
        # A different store may still be moving files. Wait for its writer to finish.
        with database.transaction(write=True) as db:
            if (
                not folder.is_dir()
                or folder.is_symlink()
                or db.execute(
                    "SELECT 1 FROM trash_trees WHERE trash_id=?", (folder.name,)
                ).fetchone()
            ):
                continue
            replacing = folder.name.startswith("replace_")
            saved = folder if replacing else folder / "resources"
            if not saved.is_dir():
                continue
            with TemporaryDirectory(dir=database.home) as partial:
                for source in saved.iterdir():
                    target = session_directory(database.home / "resources", source.name)
                    if replacing and target.exists():
                        target.rename(Path(partial) / source.name)
                    if replacing and not any(source.iterdir()):
                        source.rmdir()
                    else:
                        source.rename(target)
            saved.rmdir()
            if not replacing:
                folder.rmdir()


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
                            (identity, table, index, chunk)
                            for index, chunk in enumerate(_encode_chunks(rows))
                        ),
                    )
                    db.execute(f"DELETE FROM {table} WHERE {where}", args)
            finally:
                db.text_factory = previous_factory
        rollback.pop_all()
    return TrashedTree(identity, root, members)

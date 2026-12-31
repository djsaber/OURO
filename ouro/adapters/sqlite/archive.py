"""One consistent session tree, including side-effect facts and session-owned files."""

import json
import logging
import sqlite3
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from operator import itemgetter
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from typing import Any, BinaryIO, Literal, cast
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from ouro.kernel.content import media_data_uri
from ouro.kernel.errors import ConflictError, InvalidBundleError
from ouro.kernel.message import MessageMeta
from ouro.kernel.ports.storage import SessionBundle
from ouro.kernel.run import RunBudget, RunCheckpoint
from ouro.kernel.session import SessionMeta
from ouro.kernel.tool import ToolAuthority, validate_call_facts
from ouro.kernel.values import new_id, now

from . import records
from .database import Database, encode, stamp
from .resources import content_path, publish_content, resource_transaction, session_directory

_TABLES = (
    "sessions",
    "session_lineage",
    "mode_versions",
    "runs",
    "queued_inputs",
    "messages",
    "session_resources",
    "message_resources",
    "tool_calls",
    "tool_outcomes",
    "outcome_resources",
    "request_snapshots",
    "usage_bindings",
    "compactions",
    "delegations",
)
_MAX_BYTES = 512 * 1024 * 1024
_MAX_FILES = 10_000


def _entry(ref: dict[str, Any]) -> str:
    return f"resources/{ref['session_id']}/{ref['resource_id']}/{ref['name']}"


def _transfer(source: BinaryIO, target: BinaryIO, limit: int) -> int:
    size = 0
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise InvalidBundleError("archive exceeds transfer limits")
        target.write(chunk)
    return size


def export_bundle(database: Database, session_id: str) -> SessionBundle:
    return export_selection(database, (session_id,))[0]


def _scope(table: str) -> str:
    roots = "root_session_id IN (SELECT value FROM json_each(?))"
    if table in {"sessions", "delegations"}:
        return roots
    return f"session_id IN (SELECT session_id FROM sessions WHERE {roots})"


def export_selection(database: Database, ids: tuple[str, ...]) -> tuple[SessionBundle, int]:
    stream = cast(BinaryIO, SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b"))
    try:
        with (
            database.transaction() as db,
            ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive,
        ):
            roots = (
                sorted({records.session_row(db, sid)["root_session_id"] for sid in ids})
                if ids
                else [
                    r[0]
                    for r in db.execute(
                        "SELECT session_id FROM sessions WHERE kind='primary' ORDER BY session_id"
                    )
                ]
            )
            if ids:
                sides = db.execute(
                    "SELECT session_id FROM session_lineage WHERE kind='side' "
                    "AND source_id IN (SELECT value FROM json_each(?))",
                    (encode(roots),),
                )
                roots = sorted(set(roots).union(row[0] for row in sides))
            scope = (encode(roots),)
            if db.execute(
                f"SELECT 1 FROM sessions WHERE {_scope('sessions')} AND status='running'", scope
            ).fetchone():
                raise ConflictError("session tree is running")
            tables = {
                table: [
                    dict(r)
                    for r in db.execute(
                        f"SELECT * FROM {table} WHERE {_scope(table)} ORDER BY rowid", scope
                    )
                ]
                for table in _TABLES
            }
            remaining = _MAX_BYTES
            if len(tables["session_resources"]) + 2 > _MAX_FILES:
                raise InvalidBundleError("archive exceeds transfer limits")
            directory = database.home / "resources"
            for ref in tables["session_resources"]:
                path = content_path(directory, ref["session_id"], ref["resource_id"], ref["name"])
                with path.open("rb") as source, archive.open(_entry(ref), "w") as target:
                    remaining -= _transfer(source, cast(BinaryIO, target), remaining)
            manifest = encode(
                {
                    "format": "ouro-data",
                    "kind": "sessions",
                    "version": 9,
                    "data": {"root_session_ids": roots, "records": tables},
                }
            ).encode()
            index = encode(
                {
                    "kind": "sessions",
                    "items": [
                        {"identity": r["session_id"], "label": r["title"] or "Untitled session"}
                        for r in tables["sessions"]
                        if r["kind"] == "primary"
                    ],
                }
            ).encode()
            archive.writestr("index.json", index)
            archive.writestr("manifest.json", manifest)
            if len(index) + len(manifest) > remaining:
                raise InvalidBundleError("archive exceeds transfer limits")
        stream.seek(0)
        return stream, len(tables["sessions"])
    except BaseException:
        stream.close()
        raise


def _manifest(
    archive: ZipFile,
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    entries = archive.infolist()
    if (
        len(entries) > _MAX_FILES
        or sum(i.file_size for i in entries) > _MAX_BYTES
        or len({i.filename for i in entries}) != len(entries)
    ):
        raise InvalidBundleError("invalid archive size or duplicate entries")
    for info in entries:
        kind = stat.S_IFMT(info.external_attr >> 16)
        if info.flag_bits & 1 or kind not in {0, stat.S_IFREG}:
            raise InvalidBundleError("unsupported archive entry")
    data = json.loads(archive.read("manifest.json"))
    if (
        not isinstance(data, dict)
        or data.get("format") != "ouro-data"
        or data.get("kind") != "sessions"
        or type(data.get("version")) is not int
        or data["version"] != 9
    ):
        raise InvalidBundleError("unsupported session bundle")
    data = data["data"]
    roots, tables = data["root_session_ids"], data["records"]
    if (
        not isinstance(roots, list)
        or not all(isinstance(r, str) for r in roots)
        or not isinstance(tables, dict)
        or set(tables) != set(_TABLES)
    ):
        raise InvalidBundleError("invalid session manifest")
    for rows in tables.values():
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise InvalidBundleError("invalid record list")
    sessions = {r["session_id"] for r in tables["sessions"]}
    if set(roots) != {r["session_id"] for r in tables["sessions"] if r["kind"] == "primary"} or any(
        r["root_session_id"] not in roots or r["status"] == "running" for r in tables["sessions"]
    ):
        raise InvalidBundleError("archive must contain complete inactive session trees")
    sides = {
        r["session_id"]: r["source_id"] for r in tables["session_lineage"] if r["kind"] == "side"
    }
    if (
        sides.keys() - set(roots)
        or sides.keys() & set(sides.values())
        or any(r["parent_session_id"] in sides for r in tables["delegations"])
        or any(r["parent_session_id"] in sides for r in tables["sessions"])
    ):
        raise InvalidBundleError("side conversations must be primary leaves")
    # References to existing destination sessions must not extend the import scope.
    for table, rows in tables.items():
        scope = "parent_session_id" if table == "delegations" else "session_id"
        if any(row[scope] not in sessions for row in rows):
            raise InvalidBundleError("external session reference")
    previous_compactions: set[tuple[str, str]] = set()
    for c in tables["compactions"]:
        if (
            c["previous_id"] is not None
            and (c["session_id"], c["previous_id"]) not in previous_compactions
        ):
            raise InvalidBundleError("invalid compaction lineage")
        previous_compactions.add((c["session_id"], c["compaction_id"]))
    _validate_tools(tables)
    if tables["usage_bindings"]:
        requests = {(r["session_id"], r["request_id"]) for r in tables["request_snapshots"]}
        if any(
            (r["session_id"], r["request_id"]) not in requests for r in tables["usage_bindings"]
        ):
            raise InvalidBundleError("usage binding references unknown request")
    entries_expected = {"manifest.json"}
    for ref in tables["session_resources"]:
        entry = _entry(ref)
        if entry in entries_expected:
            raise InvalidBundleError("invalid resource reference")
        entries_expected.add(entry)
    if set(archive.namelist()) - {"index.json"} != entries_expected:
        raise InvalidBundleError("invalid archive content inventory")
    return roots, tables


def _validate_tools(tables: dict[str, list[dict[str, Any]]]) -> None:
    key = itemgetter("session_id", "run_id", "batch_id", "tool_call_id", "attempt")
    owners: dict[tuple, set[str]] = {}
    for row in tables["outcome_resources"]:
        owners.setdefault(key(row), set()).add(row["resource_id"])
    observed = set()
    for row in tables["tool_outcomes"]:
        notice = row["notice"]
        if notice is not None and (not isinstance(notice, str) or len(notice) > 512):
            raise InvalidBundleError("invalid tool outcome notice")
        attempt = key(row)
        observed.add(attempt)
        result = json.loads(row["result_json"])
        if not isinstance(result, dict) or row["is_error"] not in (0, 1):
            raise InvalidBundleError("invalid tool outcome")
        declared = set(result.get("resource_refs", ()))
        if declared != owners.get(attempt, set()):
            raise InvalidBundleError("tool outcome resource ownership is incomplete")
        parts = result.get("content")
        for block in parts if isinstance(parts, list) else ():
            if not isinstance(block, dict) or block.get("type") not in ("image", "audio", "video"):
                continue
            if "resource_id" in block and block["resource_id"] not in declared:
                raise InvalidBundleError("tool media is outside the outcome's ownership")
            uri = block.get("uri")
            if isinstance(uri, str) and media_data_uri(uri) is not None:
                raise InvalidBundleError("embedded tool media requires an owned resource")
    for row in tables["tool_calls"]:
        interaction = json.loads(row["interaction_json"]) if row["interaction_json"] else None
        if not isinstance(row["status"], str) or (
            interaction is not None and not isinstance(interaction, dict)
        ):
            raise InvalidBundleError("invalid tool interaction")
        try:
            validate_call_facts(
                row["status"],
                json.loads(row["host_json"]),
                started=row["started_at"] is not None,
                observed=key(row) in observed,
            )
        except ConflictError as exc:
            raise InvalidBundleError(str(exc)) from exc
        authority = ToolAuthority(**json.loads(row["authority_json"]))
        if row["status"] == "ready" or row["status"].startswith("waiting_"):
            row["authority_json"] = encode(
                {"binding": authority.binding, "pending_answer": authority.pending_answer}
            )


@dataclass(slots=True)
class ExternalReferences:
    owners: set[str] = field(default_factory=set)
    tools: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)


@dataclass(slots=True)
class SessionImport:
    sessions: list[SessionMeta]
    references: dict[str, ExternalReferences]
    skipped: int
    replaced: int

    @property
    def counts(self) -> tuple[int, int, int]:
        return len(self.sessions), self.skipped, self.replaced


def _input_references(
    payload: object, paths: set[str], resources: set[tuple[str, str]], session_id: str
) -> None:
    if not isinstance(payload, dict):
        raise InvalidBundleError("invalid input payload")
    required_ids = set(payload.get("resource_ids", ()))
    for attachment in payload.get("attachments", ()):
        if attachment["kind"] == "reference":
            paths.add(attachment["path"])
        elif attachment["kind"] == "upload":
            required_ids.add(attachment["resource_id"])
    if any((session_id, rid) not in resources for rid in required_ids):
        raise InvalidBundleError("input resource references are incomplete")


def _validate_row(
    table: str,
    row: dict[str, Any],
    columns: tuple[str, ...],
    references: dict[str, ExternalReferences],
    resources: set[tuple[str, str]],
) -> None:
    if table == "mode_versions":
        if type(row["version"]) is not int or row["version"] <= 0:
            raise InvalidBundleError("invalid mode version")
        snapshot = records.decode_mode_snapshot(row["modes_json"])
        references[row["session_id"]].owners.update(mode.owner_id for mode in snapshot.modes)
        return

    decoded: dict[str, Any] = {}
    for name in columns:
        value = row[name]
        if value is None:
            continue
        if name.endswith("_at"):
            if datetime.fromisoformat(value).utcoffset() is None:
                raise InvalidBundleError("archive timestamp has no timezone")
        else:
            payload = json.loads(value)
            expected_type = list if name in ("tags_json", "content_json") else dict
            if not isinstance(payload, expected_type):
                raise InvalidBundleError(f"invalid {table}.{name}")
            decoded[name] = payload

    if table == "runs":
        RunCheckpoint(**decoded["checkpoint_json"]).validate()
        if "budget_json" in decoded:
            RunBudget(**decoded["budget_json"])
        return
    if table == "messages" and "meta_json" in decoded:
        item = MessageMeta(**decoded["meta_json"]).references
    elif table == "queued_inputs" and row["status"] in ("pending", "held"):
        item = decoded["payload_json"]
    else:
        return
    sid = row["session_id"]
    _input_references(item, references[sid].paths, resources, sid)


def import_bundle(database: Database, bundle: SessionBundle) -> SessionMeta:
    result = import_selection(database, bundle, (), "error")
    return next(m for m in result.sessions if m.kind == "primary")


def _backup_resources(
    db: sqlite3.Connection,
    directory: Path,
    rollback: ExitStack,
    root: str,
    replaced: set[str],
    incoming: set[str],
) -> Path | None:
    backup = None
    for sid in replaced | incoming:
        folder = session_directory(directory, sid)
        present = folder.exists()
        if not present and sid not in incoming:
            continue
        if present and sid not in replaced:
            raise ConflictError("resource path already exists")
        if backup is None:
            # The same resource IDs may have different bytes. Commit a temporary
            # trash ID with the incoming rows so recovery can tell them apart.
            backup = directory.parent / "trash" / "sessions" / new_id("replace")
            backup.mkdir(parents=True)
            rollback.callback(backup.rmdir)
            db.execute("INSERT INTO trash_trees VALUES (?,?,?)", (backup.name, root, stamp(now())))
        saved = backup / sid
        if present:
            folder.rename(saved)
            rollback.callback(saved.rename, folder)
        else:
            # The incoming session had no resource directory before this import.
            saved.mkdir()
            rollback.callback(saved.rmdir)
    return backup


def discard_backup(database: Database, backup: Path) -> None:
    # Concurrent openers can also finish a committed replacement. Retire the
    # directory under the writer lock, then delete the old bytes outside it.
    try:
        with TemporaryDirectory(dir=database.home) as temporary:
            with database.transaction(write=True) as db:
                if backup.exists():
                    backup.rename(Path(temporary) / "old")
                db.execute("DELETE FROM trash_trees WHERE trash_id=?", (backup.name,))
    except OSError, sqlite3.Error:
        logging.getLogger(__name__).warning(
            "Sessions replaced but could not discard backup %s", backup, exc_info=True
        )


def import_selection(
    database: Database,
    bundle: SessionBundle,
    ids: tuple[str, ...],
    existing: Literal["error", "skip", "replace"],
) -> SessionImport:
    try:
        with ZipFile(bundle) as archive, TemporaryDirectory(dir=database.home) as temporary:
            roots, tables = _manifest(archive)
            owners = {r["session_id"]: r["root_session_id"] for r in tables["sessions"]}
            if set(ids) - owners.keys():
                raise InvalidBundleError("selected session is absent from the archive")
            selected = {owners[sid] for sid in ids} if ids else set(roots)
            sides = {
                r["session_id"]: r["source_id"]
                for r in tables["session_lineage"]
                if r["kind"] == "side" and r["source_id"] in selected
            }
            selected.update(sides)
            if existing == "error" and len(selected - sides.keys()) != 1:
                raise InvalidBundleError("expected one session tree")
            # Exclude already skipped trees before reading their media. The writer below
            # checks for any new collisions while the files were being staged.
            skipped_roots = set()
            if existing == "skip" and tables["session_resources"]:
                with database.transaction() as db:
                    collisions = db.execute(
                        "SELECT session_id FROM sessions WHERE session_id IN "
                        "(SELECT value FROM json_each(?))",
                        (encode([sid for sid, root in owners.items() if root in selected]),),
                    )
                    skipped_roots = {owners[r[0]] for r in collisions}
                skipped_roots.update(side for side, main in sides.items() if main in skipped_roots)
                selected -= skipped_roots
            files: dict[tuple[str, str], Path] = {}
            backup = None
            replaced_ids: set[str] = set()
            directory = database.home / "resources"
            for ref in tables["session_resources"]:
                if owners[ref["session_id"]] not in selected:
                    continue
                path = Path(temporary) / str(len(files))
                with archive.open(_entry(ref)) as source, path.open("wb") as stream:
                    _transfer(cast(BinaryIO, source), stream, _MAX_BYTES)
                files[ref["session_id"], ref["resource_id"]] = path
            with resource_transaction(database, durable=existing == "replace") as (db, rollback):
                db.execute("PRAGMA defer_foreign_keys=ON")
                for row in tables["sessions"]:
                    root = row["root_session_id"]
                    if root not in selected:
                        continue
                    current = db.execute(
                        "SELECT root_session_id,kind FROM sessions WHERE session_id=?",
                        (row["session_id"],),
                    ).fetchone()
                    if current is None:
                        continue
                    if existing == "error":
                        raise ConflictError("session already exists")
                    if existing == "skip":
                        skipped_roots.add(root)
                    elif (current[0], current[1]) != (root, row["kind"]):
                        raise ConflictError("session identity belongs to a different tree")
                if existing == "skip":
                    skipped_roots.update(
                        side for side, main in sides.items() if main in skipped_roots
                    )
                    selected -= skipped_roots
                if existing == "replace":
                    scope = (encode(sorted(selected)),)
                    current_trees = db.execute(
                        f"SELECT session_id,active_run_id FROM sessions WHERE {_scope('sessions')}",
                        scope,
                    ).fetchall()
                    if any(r["active_run_id"] for r in current_trees):
                        raise ConflictError("cannot replace a session with active work")
                    replaced_ids = {r["session_id"] for r in current_trees}
                    for table in reversed(_TABLES):
                        db.execute(f"DELETE FROM {table} WHERE {_scope(table)}", scope)
                tables = {
                    table: [
                        r
                        for r in rows
                        if owners[
                            r["parent_session_id" if table == "delegations" else "session_id"]
                        ]
                        in selected
                    ]
                    for table, rows in tables.items()
                }
                if db.execute(
                    "SELECT 1 FROM prepared_resources WHERE session_id IN "
                    "(SELECT value FROM json_each(?)) LIMIT 1",
                    (encode([row["session_id"] for row in tables["sessions"]]),),
                ).fetchone():
                    raise ConflictError("session identity has prepared uploads")
                references = {r["session_id"]: ExternalReferences() for r in tables["sessions"]}
                resources = {
                    (r["session_id"], r["resource_id"]) for r in tables["session_resources"]
                }
                for r in tables["tool_calls"]:
                    references[r["session_id"]].tools.add(r["tool_name"])
                for table in _TABLES:
                    cols = tuple(r["name"] for r in db.execute(f"PRAGMA table_info({table})"))
                    expected = set(cols)
                    validate = tuple(c for c in cols if c.endswith(("_json", "_at")))
                    insert = f"INSERT INTO {table} VALUES ({','.join('?' for _ in cols)})"
                    for row in tables[table]:
                        if not expected <= row.keys():
                            raise InvalidBundleError(f"invalid {table} fields")
                        _validate_row(table, row, validate, references, resources)
                        db.execute(insert, tuple(row[c] for c in cols))
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise InvalidBundleError("invalid record reference")
                for root in selected:
                    count = db.execute(
                        "WITH RECURSIVE tree(id) AS (SELECT ? UNION "
                        "SELECT s.session_id FROM sessions s JOIN tree "
                        "ON s.parent_session_id=tree.id) "
                        "SELECT count(*) FROM tree",
                        (root,),
                    ).fetchone()[0]
                    if count != sum(r["root_session_id"] == root for r in tables["sessions"]):
                        raise InvalidBundleError("disconnected session tree")
                    links = db.execute(
                        "SELECT s.session_id FROM sessions s JOIN delegations d "
                        "ON s.delegation_id=d.delegation_id WHERE s.root_session_id=? "
                        "AND s.session_id IS NOT d.child_session_id LIMIT 1",
                        (root,),
                    ).fetchone()
                    outside = db.execute(
                        "SELECT 1 FROM delegations d LEFT JOIN sessions child "
                        "ON child.session_id=d.child_session_id WHERE d.root_session_id=? AND "
                        "d.child_session_id IS NOT NULL AND ((child.session_id IS NOT NULL "
                        "AND child.delegation_id IS NOT d.delegation_id) OR "
                        "(child.session_id IS NULL AND d.status NOT IN "
                        "('requested','failed','cancelled'))) LIMIT 1",
                        (root,),
                    ).fetchone()
                    if links or outside:
                        raise InvalidBundleError("broken child delegation")
                for s in tables["sessions"]:
                    detail = records.snapshot(db, s["session_id"])
                    if detail.side_owner:
                        parent = db.execute(
                            "SELECT kind FROM sessions WHERE session_id=?", (detail.side_owner,)
                        ).fetchone()
                        if parent and not records.snapshot(db, detail.side_owner).can_delegate:
                            raise InvalidBundleError("a side conversation requires a main session")
                    active = detail.state.active_run_id
                    if (active is not None) != (detail.state.status == "suspended"):
                        raise InvalidBundleError("inconsistent active run")
                    if active is not None:
                        run = records.get_run(db, s["session_id"], active)
                        if (
                            run.status != "suspended"
                            or run.history_epoch != detail.state.history_epoch
                        ):
                            raise InvalidBundleError("inconsistent suspended run")
                    head = db.execute(
                        "SELECT message_id FROM messages WHERE session_id=? ORDER BY seq "
                        "DESC LIMIT 1",
                        (s["session_id"],),
                    ).fetchone()
                    if (head[0] if head else None) != detail.state.last_message_id:
                        raise InvalidBundleError("inconsistent message head")
                directory.mkdir(exist_ok=True)
                if existing == "replace" and selected:
                    backup = _backup_resources(
                        db,
                        directory,
                        rollback,
                        min(selected),
                        replaced_ids,
                        {sid for sid, _ in files},
                    )
                for ref in tables["session_resources"]:
                    path = files[ref["session_id"], ref["resource_id"]]
                    target = content_path(
                        directory, ref["session_id"], ref["resource_id"], ref["name"]
                    )
                    publish_content(path, target, rollback)
                result = SessionImport(
                    [
                        records.meta(records.session_row(db, r["session_id"]))
                        for r in tables["sessions"]
                    ],
                    references,
                    sum(root in skipped_roots for root in owners.values()),
                    len(replaced_ids),
                )
            if backup is not None:
                discard_backup(database, backup)
            return result
    except (BadZipFile, KeyError, TypeError, ValueError, sqlite3.Error, UnicodeError) as exc:
        if isinstance(exc, (InvalidBundleError, ConflictError)):
            raise
        raise InvalidBundleError("invalid session archive") from exc

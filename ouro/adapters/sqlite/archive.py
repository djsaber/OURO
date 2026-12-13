"""One consistent session tree, including side-effect facts and session-owned files."""

import hashlib
import json
import sqlite3
import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from typing import Any, BinaryIO, Literal, cast
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from ouro.kernel.content import media_data_uri
from ouro.kernel.errors import ConflictError, InvalidBundleError
from ouro.kernel.ports.storage import SessionBundle
from ouro.kernel.session import ActiveMode, SessionMeta, SessionModeState

from . import records
from .database import Database, encode
from .resources import content_path, publish_content, resource_transaction, session_directory

_TABLES = (
    "sessions",
    "session_lineage",
    "mode_versions",
    "session_modes",
    "runs",
    "queued_inputs",
    "messages",
    "session_resources",
    "message_resources",
    "tool_calls",
    "tool_starts",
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
    return f"resources/{ref['session_id']}/{ref['resource_id']}"


def _transfer(source: BinaryIO, target: BinaryIO, limit: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise InvalidBundleError("archive exceeds transfer limits")
        digest.update(chunk)
        target.write(chunk)
    return digest.hexdigest(), size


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
            for ref in tables["session_resources"]:
                path = content_path(
                    database.home / "resources", ref["session_id"], ref["resource_id"]
                )
                with path.open("rb") as source, archive.open(_entry(ref), "w") as target:
                    ref["digest"], ref["size"] = _transfer(
                        source, cast(BinaryIO, target), remaining
                    )
                    remaining -= ref["size"]
            manifest = encode(
                {
                    "format": "ouro-data",
                    "kind": "sessions",
                    "version": 1,
                    "data": {"root_session_ids": roots, "records": tables},
                }
            ).encode()
            index = encode(
                {
                    "format": "ouro-data-index",
                    "version": 1,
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
        or data["version"] != 1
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
    # References to existing destination sessions must not extend the import scope.
    for table, rows in tables.items():
        scope = "parent_session_id" if table == "delegations" else "session_id"
        if any(row[scope] not in sessions for row in rows):
            raise InvalidBundleError("external session reference")
    if "index.json" in archive.namelist():
        index = json.loads(archive.read("index.json"))
        items = [
            {"identity": r["session_id"], "label": r["title"] or "Untitled session"}
            for r in tables["sessions"]
            if r["kind"] == "primary"
        ]
        if index != {"format": "ouro-data-index", "version": 1, "kind": "sessions", "items": items}:
            raise InvalidBundleError("selection index does not match the session manifest")
    previous_compactions: set[tuple[str, str]] = set()
    for c in tables["compactions"]:
        if (
            c["previous_id"] is not None
            and (c["session_id"], c["previous_id"]) not in previous_compactions
        ):
            raise InvalidBundleError("invalid compaction lineage")
        previous_compactions.add((c["session_id"], c["compaction_id"]))
    starts = {
        (r["run_id"], r["batch_id"], r["tool_call_id"], r["attempt"]) for r in tables["tool_starts"]
    }
    outcomes = {
        (r["run_id"], r["batch_id"], r["tool_call_id"], r["attempt"]): r["is_error"]
        for r in tables["tool_outcomes"]
    }
    owners: dict[tuple, set[str]] = {}
    for row in tables["outcome_resources"]:
        ownership_key = (
            row["session_id"],
            row["run_id"],
            row["batch_id"],
            row["tool_call_id"],
            row["attempt"],
        )
        owners.setdefault(ownership_key, set()).add(row["resource_id"])
    for row in tables["tool_outcomes"]:
        ownership_key = (
            row["session_id"],
            row["run_id"],
            row["batch_id"],
            row["tool_call_id"],
            row["attempt"],
        )
        result = json.loads(row["result_json"])
        declared = set(result.get("resource_refs", ()))
        if declared != owners.get(ownership_key, set()):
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
    for call in tables["tool_calls"]:
        key = (call["run_id"], call["batch_id"], call["tool_call_id"], call["attempt"])
        if call["status"] == "running" and key not in starts:
            raise InvalidBundleError("running tool has no durable start")
        if key in outcomes and call["status"] in {"unknown_outcome", "aborted"} and key in starts:
            continue
        if key in outcomes or call["status"] in {"completed", "failed"}:
            if key not in outcomes or call["status"] != (
                "failed" if outcomes[key] else "completed"
            ):
                raise InvalidBundleError("tool status disagrees with its outcome")
    entries_expected = {"manifest.json"}
    for ref in tables["session_resources"]:
        digest, size = ref["digest"], ref["size"]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or type(size) is not int
            or size < 0
            or _entry(ref) in entries_expected
        ):
            raise InvalidBundleError("invalid resource reference")
        entries_expected.add(_entry(ref))
    if set(archive.namelist()) - {"index.json"} != entries_expected:
        raise InvalidBundleError("invalid archive content inventory")
    return roots, tables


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
    payload: dict[str, Any], paths: set[str], resources: set[tuple[str, str]], session_id: str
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


def import_bundle(database: Database, bundle: SessionBundle) -> SessionMeta:
    result = import_selection(database, bundle, (), "error")
    return next(m for m in result.sessions if m.kind == "primary")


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
            if existing == "error" and len(selected) != 1:
                raise InvalidBundleError("expected one session tree")
            files: list[tuple[Path, Path]] = []
            replaced_ids: list[str] = []
            directory = database.home / "resources"
            with resource_transaction(database) as (db, rollback):
                db.execute("PRAGMA defer_foreign_keys=ON")
                skipped = replaced = 0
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
                        selected.remove(root)
                        skipped += sum(s["root_session_id"] == root for s in tables["sessions"])
                    elif (current[0], current[1]) != (root, row["kind"]):
                        raise ConflictError("session identity belongs to a different tree")
                if existing == "replace":
                    scope = (encode(sorted(selected)),)
                    current_trees = db.execute(
                        f"SELECT session_id,active_run_id FROM sessions WHERE {_scope('sessions')}",
                        scope,
                    ).fetchall()
                    if any(r["active_run_id"] for r in current_trees):
                        raise ConflictError("cannot replace a session with active work")
                    replaced = len(current_trees)
                    replaced_ids = [r["session_id"] for r in current_trees]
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
                for ref in tables["session_resources"]:
                    target = content_path(directory, ref["session_id"], ref["resource_id"])
                    path = Path(temporary) / str(len(files))
                    with archive.open(_entry(ref)) as source, path.open("wb") as stream:
                        actual = _transfer(cast(BinaryIO, source), stream, _MAX_BYTES)
                    if actual != (ref.pop("digest"), ref.pop("size")):
                        raise InvalidBundleError("resource bytes do not match manifest")
                    files.append((path, target))
                references = {r["session_id"]: ExternalReferences() for r in tables["sessions"]}
                resources = {
                    (r["session_id"], r["resource_id"]) for r in tables["session_resources"]
                }
                for r in tables["tool_calls"]:
                    references[r["session_id"]].tools.add(r["tool_name"])
                for table in _TABLES:
                    cols = tuple(r["name"] for r in db.execute(f"PRAGMA table_info({table})"))
                    expected = set(cols)
                    for row in tables[table]:
                        if row.keys() != expected:
                            raise InvalidBundleError(f"invalid {table} fields")
                        for name, value in row.items():
                            if name.endswith("_json") and value is not None:
                                payload = json.loads(value)
                                expected_type = (
                                    list
                                    if name
                                    in {
                                        "tags_json",
                                        "modes_json",
                                        "content_json",
                                        "projection_tags_json",
                                    }
                                    else dict
                                )
                                if not isinstance(payload, expected_type):
                                    raise InvalidBundleError(f"invalid {table}.{name}")
                                if name == "modes_json":
                                    for m in payload:
                                        mode = ActiveMode(**m)
                                        references[row["session_id"]].owners.add(mode.owner_id)
                                if (table, name) in {
                                    ("queued_inputs", "payload_json"),
                                    ("messages", "meta_json"),
                                }:
                                    sid = row["session_id"]
                                    metadata = cast(dict[str, Any], payload)
                                    item = (
                                        metadata
                                        if table == "queued_inputs"
                                        else metadata.get("input", {})
                                    )
                                    _input_references(item, references[sid].paths, resources, sid)
                            if name.endswith("_at") and value is not None:
                                if datetime.fromisoformat(value).utcoffset() is None:
                                    raise InvalidBundleError("archive timestamp has no timezone")
                        db.execute(
                            f"INSERT INTO {table} VALUES ({','.join('?' for _ in cols)})",
                            tuple(row[c] for c in cols),
                        )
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
                    original = db.execute(
                        "SELECT modes_json FROM mode_versions WHERE session_id=? AND version=?",
                        (s["session_id"], s["mode_version"]),
                    ).fetchone()
                    if original is None or detail.modes != SessionModeState(
                        tuple(ActiveMode(**m) for m in json.loads(original[0]))
                    ):
                        raise InvalidBundleError("inconsistent active modes")
                directory.mkdir(exist_ok=True)
                for sid in replaced_ids:
                    folder = session_directory(directory, sid)
                    if folder.exists():
                        backup = folder.rename(Path(temporary) / ("backup-" + sid))
                        rollback.callback(backup.rename, folder)
                for path, target in files:
                    if target.exists():
                        raise ConflictError("resource path already exists")
                    publish_content(path, target, rollback)
                return SessionImport(
                    [
                        records.meta(records.session_row(db, r["session_id"]))
                        for r in tables["sessions"]
                    ],
                    references,
                    skipped,
                    replaced,
                )
    except (BadZipFile, KeyError, TypeError, ValueError, sqlite3.Error, UnicodeError) as exc:
        if isinstance(exc, (InvalidBundleError, ConflictError)):
            raise
        raise InvalidBundleError("invalid session archive") from exc

import errno
import ntpath
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import mkstemp
from typing import BinaryIO
from uuid import NAMESPACE_URL, uuid5

from ouro.kernel.content import media_data_uri
from ouro.kernel.errors import ConflictError, ResourceInUseError
from ouro.kernel.message import MessageRecord, ResourceRef
from ouro.kernel.tool import ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject, new_id

from . import records
from .database import Database, encode, required, stamp


def _owned_directory(parent: Path | str, identity: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", identity):
        raise ValueError("invalid resource directory")
    folder = os.path.join(parent, identity)
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return folder
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", False):
        raise ValueError("linked resource directory")
    return folder


def session_directory(directory: Path, sid: str) -> Path:
    return Path(_owned_directory(directory, sid))


def _resource_file(session: str, rid: str, name: str) -> str:
    if (
        name in {"", ".", ".."}
        or "/" in name
        or "\\" in name
        or ":" in name
        or ntpath.isreserved(name)
    ):
        raise ValueError("invalid resource filename")
    return os.path.join(_owned_directory(session, rid), name)


def content_path(directory: Path, sid: str, rid: str, name: str) -> Path:
    return Path(_resource_file(_owned_directory(directory, sid), rid, name))


def resource_refs(directory: Path, sid: str, rows: Iterable[sqlite3.Row]) -> Iterator[ResourceRef]:
    session = None
    for rid, name, mime, created, internal in rows:
        if session is None:
            session = _owned_directory(directory, sid)
        size = os.path.getsize(_resource_file(session, rid, name))
        yield ResourceRef(rid, size, name, mime, datetime.fromisoformat(created), bool(internal))


@contextmanager
def stage_content(directory: Path, source: BinaryIO) -> Iterator[tuple[Path, int]]:
    if not directory.is_dir():
        directory.mkdir(exist_ok=True)
    fd, temporary = mkstemp(dir=directory, prefix=".incoming-")
    try:
        with os.fdopen(fd, "wb") as stream:
            shutil.copyfileobj(source, stream)
            stream.flush()
            os.fsync(fd)
            size = stream.tell()
        yield Path(temporary), size
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def publish_content(source: Path, target: Path, rollback: ExitStack) -> None:
    folder = target.parent
    session = folder.parent
    if not session.exists():
        session.mkdir()
        rollback.callback(session.rmdir)
    try:
        folder.mkdir()
    except FileExistsError as exc:
        raise ConflictError("resource path already exists") from exc
    rollback.callback(folder.rmdir)
    os.replace(source, target)
    rollback.callback(target.unlink, missing_ok=True)


def _remove_empty_directory(folder: Path | str) -> None:
    try:
        os.rmdir(folder)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _remove_content(path: Path) -> None:
    path.unlink(missing_ok=True)
    _remove_empty_directory(path.parent)


@contextmanager
def resource_transaction(
    database: Database, *, durable: bool = False
) -> Iterator[tuple[sqlite3.Connection, ExitStack]]:
    with ExitStack() as rollback:
        with database.transaction(write=True, durable=durable) as db:
            yield db, rollback
        rollback.pop_all()


def copy_resources(
    db: sqlite3.Connection,
    directory: Path,
    rollback: ExitStack,
    source: str,
    target: str,
    ids: Iterable[str],
) -> None:
    for rid in ids:
        row = required(
            db.execute(
                "SELECT name,media_type,created_at,internal FROM session_resources "
                "WHERE session_id=? AND resource_id=?",
                (source, rid),
            ).fetchone(),
            rid,
        )
        inserted = db.execute(
            "INSERT INTO session_resources VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(session_id,resource_id) DO NOTHING",
            (target, rid, *row),
        )
        if inserted.rowcount:
            name = row["name"]
            with (
                content_path(directory, source, rid, name).open("rb") as stream,
                stage_content(directory, stream) as (staged, _),
            ):
                path = content_path(directory, target, rid, name)
                publish_content(staged, path, rollback)


class CapturedMedia:
    """Stage observed bytes, then publish their session ownership with the consuming fact."""

    def __init__(self, database: Database, staging: ExitStack) -> None:
        self.database = database
        self.directory = database.home / "resources"
        self.staging = staging
        self.captures: list[tuple[Path, ResourceRef]] = []

    def capture(
        self, block: JsonObject, name: str, *, observation: tuple[str | int, ...] = ()
    ) -> JsonObject:
        if isinstance(block.get("resource_id"), str):
            return block
        uri = block.get("uri")
        data = media_data_uri(uri) if isinstance(uri, str) else None
        if data is None:
            return block
        prefix, raw = data
        mime = str(block.get("media_type") or prefix[5:].split(";")[0])
        path, size = self.staging.enter_context(stage_content(self.directory, BytesIO(raw)))
        rid = (
            "res_" + uuid5(NAMESPACE_URL, encode(observation)).hex if observation else new_id("res")
        )
        ref = ResourceRef(rid, size, name, mime, internal=True)
        self.captures.append((path, ref))
        captured: JsonObject = {"type": block["type"], "media_type": mime, "resource_id": rid}
        if prefix != f"data:{mime};base64":
            captured["uri_prefix"] = prefix
        return captured

    def tool_outcome(self, rid: str, outcome: ToolOutcomeRecord) -> ToolOutcomeRecord:
        parts = outcome.result.get("content")
        if not isinstance(parts, list):
            return outcome
        values: list[Json] = []
        refs = (
            list(original)
            if isinstance(original := outcome.result.get("resource_refs"), list)
            else []
        )
        for index, block in enumerate(parts):
            if isinstance(block, dict) and block.get("type") in ("audio", "video", "image"):
                block = self.capture(
                    block,
                    "tool-media",
                    observation=(
                        rid,
                        outcome.batch_id,
                        outcome.tool_call_id,
                        outcome.attempt,
                        index,
                    ),
                )
                if isinstance(identity := block.get("resource_id"), str):
                    if identity not in refs:
                        refs.append(identity)
                    block = {k: v for k, v in block.items() if k != "uri"}
            values.append(block)
        result = outcome.result | {"content": values}
        if refs:
            result["resource_refs"] = refs
        return replace(outcome, result=result)

    def tool_messages(
        self, messages: tuple[MessageRecord, ...], outcomes: tuple[ToolOutcomeRecord, ...]
    ) -> tuple[MessageRecord, ...]:
        results = {(o.batch_id, o.tool_call_id): o for o in outcomes}
        frames = []
        for message in messages:
            if message.role != "tool_result" or not isinstance(message.content, list):
                frames.append(message)
                continue
            refs = list(message.resource_ids)
            blocks = []
            for block in message.content:
                cid = block.get("tool_call_id")
                batch = block.get("batch_id", message.turn_id)
                if (
                    isinstance(batch, str)
                    and isinstance(cid, str)
                    and block.get("type") == "tool_result"
                ):
                    outcome = results.get((batch, cid))
                    if outcome is not None:
                        block = block | {"result": outcome.result, "is_error": outcome.is_error}
                        identities = outcome.result.get("resource_refs")
                        if isinstance(identities, list):
                            refs.extend(
                                r for r in identities if isinstance(r, str) and r not in refs
                            )
                blocks.append(block)
            frames.append(replace(message, content=blocks, resource_ids=tuple(refs)))
        return tuple(frames)

    @contextmanager
    def transaction(self, sid: str, *, durable: bool = False) -> Iterator[sqlite3.Connection]:
        with resource_transaction(self.database, durable=durable) as (db, rollback):
            for path, ref in self.captures:
                inserted = db.execute(
                    "INSERT INTO session_resources VALUES (?,?,?,?,?,1) "
                    "ON CONFLICT(session_id,resource_id) DO NOTHING",
                    (sid, ref.resource_id, ref.name, ref.media_type, stamp(ref.created_at)),
                )
                target = content_path(self.directory, sid, ref.resource_id, ref.name)
                if inserted.rowcount:
                    publish_content(path, target, rollback)
                else:
                    with path.open("rb") as incoming, target.open("rb") as observed:
                        while chunk := incoming.read(65536):
                            if chunk != observed.read(len(chunk)):
                                raise ConflictError("tool observation already recorded")
                        if observed.read(1):
                            raise ConflictError("tool observation already recorded")
            yield db


@contextmanager
def input_transaction(
    database: Database, sid: str, messages: tuple[MessageRecord, ...]
) -> Iterator[tuple[sqlite3.Connection, tuple[MessageRecord, ...]]]:
    normalized = list(messages)
    with ExitStack() as staging:
        media = CapturedMedia(database, staging)
        for index, message in enumerate(messages):
            if message.meta.get("semantic_tag") != "attachments" or not isinstance(
                message.content, list
            ):
                continue
            blocks = list(message.content)
            ids = list(message.resource_ids)
            for pos, block in enumerate(blocks):
                if isinstance(name := block.get("capture_name"), str):
                    blocks[pos] = media.capture(block, name)
                    identity = blocks[pos].get("resource_id")
                    if isinstance(identity, str):
                        ids.append(identity)
            normalized[index] = replace(message, content=blocks, resource_ids=tuple(ids))
        with media.transaction(sid) as db:
            yield db, tuple(normalized)


class Resources:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.directory = database.home / "resources"

    def put(
        self,
        session_id: str,
        source: BinaryIO,
        *,
        name: str,
        media_type: str,
        prepared: bool = False,
        history_epoch: int | None = None,
    ) -> ResourceRef:
        rid = new_id("res")
        with stage_content(self.directory, source) as (path, size):
            ref = ResourceRef(rid, size, name, media_type)
            with resource_transaction(self.db) as (db, rollback):
                if prepared:
                    if db.execute(
                        "SELECT 1 FROM sessions WHERE session_id=?", (session_id,)
                    ).fetchone():
                        raise ConflictError("draft identity already belongs to a session")
                elif (
                    history_epoch is not None
                    and records.history_epoch(db, session_id) != history_epoch
                ):
                    raise ConflictError("session history changed while importing attachments")
                table = "prepared_resources" if prepared else "session_resources"
                db.execute(
                    f"INSERT INTO {table} VALUES (?,?,?,?,?,0)",
                    (
                        session_id,
                        ref.resource_id,
                        name,
                        media_type,
                        ref.created_at.isoformat(),
                    ),
                )
                target = content_path(self.directory, session_id, rid, name)
                publish_content(path, target, rollback)
            return ref

    def release_prepared(self, identity: str, retain: tuple[str, ...]) -> None:
        with self.db.transaction(write=True, durable=True) as db:
            rows = db.execute(
                "DELETE FROM prepared_resources WHERE session_id=? AND resource_id NOT IN "
                "(SELECT value FROM json_each(?)) RETURNING resource_id,name",
                (identity, encode(retain)),
            ).fetchall()
        folder = _owned_directory(self.directory, identity)
        for rid, name in rows:
            _remove_content(Path(_resource_file(folder, rid, name)))
        _remove_empty_directory(folder)

    def list(
        self, session_id: str, *, prepared: bool = False, ids: tuple[str, ...] | None = None
    ) -> list[ResourceRef]:
        with self.db.transaction() as db:
            if not prepared:
                records.history_epoch(db, session_id)
            table = "prepared_resources" if prepared else "session_resources"
            selected = "" if ids is None else " AND resource_id IN (SELECT value FROM json_each(?))"
            rows = db.execute(
                "SELECT resource_id,name,media_type,created_at,internal "
                f"FROM {table} WHERE session_id=?{selected} ORDER BY resource_id",
                (session_id,) if ids is None else (session_id, encode(ids)),
            )
            return list(resource_refs(self.directory, session_id, rows))

    def open(self, session_id: str, resource_id: str, *, prepared: bool = False) -> BinaryIO:
        table = "prepared_resources" if prepared else "session_resources"
        with self.db.transaction() as db:
            row = required(
                db.execute(
                    f"SELECT name FROM {table} WHERE session_id=? AND resource_id=?",
                    (session_id, resource_id),
                ).fetchone(),
                resource_id,
            )
        folder = _owned_directory(self.directory, session_id)
        return open(_resource_file(folder, resource_id, row["name"]), "rb")

    def remove(self, session_id: str, resource_id: str) -> bool:
        with self.db.transaction(write=True, durable=True) as db:
            if records.session_row(db, session_id)["active_run_id"]:
                raise ConflictError("session has an active Run")
            row = required(
                db.execute(
                    "SELECT name FROM session_resources WHERE session_id=? AND resource_id=?",
                    (session_id, resource_id),
                ).fetchone(),
                resource_id,
            )
            if db.execute(
                "SELECT 1 FROM message_resources WHERE session_id=? AND resource_id=? "
                "UNION ALL SELECT 1 FROM outcome_resources WHERE session_id=? AND resource_id=? "
                "UNION ALL SELECT 1 FROM queued_inputs q, "
                "json_each(q.payload_json,'$.resource_ids') r "
                "WHERE q.session_id=? AND q.status IN ('pending','held') AND r.value=? LIMIT 1",
                (session_id, resource_id) * 3,
            ).fetchone():
                raise ResourceInUseError(
                    "resource is referenced by session input, history or a tool outcome"
                )
            path = content_path(self.directory, session_id, resource_id, row["name"])
            db.execute(
                "DELETE FROM session_resources WHERE session_id=? AND resource_id=?",
                (session_id, resource_id),
            )
        try:
            _remove_content(path)
        except OSError:
            return False
        return True

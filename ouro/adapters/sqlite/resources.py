import os
import re
import shutil
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from uuid import NAMESPACE_URL, uuid5

from ouro.kernel.content import media_data_uri
from ouro.kernel.errors import ConflictError, ResourceInUseError
from ouro.kernel.message import MessageRecord, ResourceRef
from ouro.kernel.tool import ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject, new_id

from . import records
from .database import Database, encode, required, stamp


def session_directory(directory: Path, sid: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", sid) or (directory / sid).is_symlink():
        raise ValueError("invalid session directory")
    return directory / sid


def content_path(directory: Path, sid: str, rid: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", rid):
        raise ValueError("invalid resource identity")
    return session_directory(directory, sid) / rid


@contextmanager
def stage_content(directory: Path, source: BinaryIO) -> Iterator[Path]:
    directory.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=directory, prefix=".incoming-", delete=False) as stream:
        path = Path(stream.name)
        try:
            shutil.copyfileobj(source, stream)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            path.unlink(missing_ok=True)
            raise
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def publish_content(source: Path, target: Path, rollback: ExitStack) -> None:
    if not target.parent.exists():
        target.parent.mkdir()
        rollback.callback(target.parent.rmdir)
    os.replace(source, target)
    rollback.callback(target.unlink, missing_ok=True)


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
            with (
                content_path(directory, source, rid).open("rb") as stream,
                stage_content(directory, stream) as staged,
            ):
                publish_content(staged, content_path(directory, target, rid), rollback)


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
        path = self.staging.enter_context(stage_content(self.directory, BytesIO(raw)))
        rid = (
            "res_" + uuid5(NAMESPACE_URL, encode(observation)).hex if observation else new_id("res")
        )
        ref = ResourceRef(rid, len(raw), name, mime, internal=True)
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
                target = content_path(self.directory, sid, ref.resource_id)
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
        with stage_content(self.directory, source) as path:
            ref = ResourceRef(new_id("res"), path.stat().st_size, name, media_type)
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
                publish_content(
                    path, content_path(self.directory, session_id, ref.resource_id), rollback
                )
            return ref

    def release_prepared(self, identity: str, retain: tuple[str, ...]) -> None:
        with self.db.transaction(write=True, durable=True) as db:
            rows = db.execute(
                "DELETE FROM prepared_resources WHERE session_id=? AND resource_id NOT IN "
                "(SELECT value FROM json_each(?)) RETURNING resource_id",
                (identity, encode(retain)),
            ).fetchall()
        for row in rows:
            content_path(self.directory, identity, row[0]).unlink(missing_ok=True)
        folder = session_directory(self.directory, identity)
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()

    def list(
        self, session_id: str, *, prepared: bool = False, ids: tuple[str, ...] | None = None
    ) -> list[ResourceRef]:
        with self.db.transaction() as db:
            if not prepared:
                records.history_epoch(db, session_id)
            table = "prepared_resources" if prepared else "session_resources"
            selected = "" if ids is None else " AND resource_id IN (SELECT value FROM json_each(?))"
            return [
                ResourceRef(
                    r[0],
                    content_path(self.directory, session_id, r[0]).stat().st_size,
                    r[1],
                    r[2],
                    datetime.fromisoformat(r[3]),
                    bool(r[4]),
                )
                for r in db.execute(
                    "SELECT resource_id,name,media_type,created_at,internal "
                    f"FROM {table} WHERE session_id=?{selected} ORDER BY resource_id",
                    (session_id,) if ids is None else (session_id, encode(ids)),
                )
            ]

    @contextmanager
    def open(
        self, session_id: str, resource_id: str, *, prepared: bool = False
    ) -> Iterator[BinaryIO]:
        table = "prepared_resources" if prepared else "session_resources"
        with self.db.transaction() as db:
            required(
                db.execute(
                    f"SELECT 1 FROM {table} WHERE session_id=? AND resource_id=?",
                    (session_id, resource_id),
                ).fetchone(),
                resource_id,
            )
        with content_path(self.directory, session_id, resource_id).open("rb") as stream:
            yield stream

    def remove(self, session_id: str, resource_id: str) -> bool:
        with self.db.transaction(write=True, durable=True) as db:
            if records.session_row(db, session_id)["active_run_id"]:
                raise ConflictError("session has an active Run")
            required(
                db.execute(
                    "SELECT 1 FROM session_resources WHERE session_id=? AND resource_id=?",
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
            db.execute(
                "DELETE FROM session_resources WHERE session_id=? AND resource_id=?",
                (session_id, resource_id),
            )
        try:
            content_path(self.directory, session_id, resource_id).unlink(missing_ok=True)
        except OSError:
            return False
        return True

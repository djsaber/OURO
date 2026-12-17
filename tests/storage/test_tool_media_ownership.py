import base64
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from io import BytesIO
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import (
    ConflictError,
    InvalidBundleError,
    MissingRecordError,
    ResourceInUseError,
)
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolCallRecord, ToolOutcomeRecord
from ouro.kernel.values import now


@contextmanager
def started(home):
    with SQLiteStore(home) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        frame = MessageRecord(
            "assistant",
            [{"type": "tool_call", "name": "Render", "tool_call_id": "call", "arguments": {}}],
        )
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(frame,)
        )
        call = ToolCallRecord("batch", "call", 0, "Render", status="running", started_at=now())
        store.ledger.commit_tool_batch(sid, run, calls=(call,), outcomes=())
        yield store, sid, run, frame


def output(uri, kind="image", mime="image/png", **fields):
    return ToolOutcomeRecord(
        "batch",
        "call",
        1,
        {
            "content": [
                {"type": "text", "text": "rendered"},
                {"type": kind, "media_type": mime, "uri": uri, **fields},
            ]
        },
    )


@pytest.mark.parametrize(
    ("kind", "mime"), [("image", "image/png"), ("audio", "audio/wav"), ("video", "video/mp4")]
)
@pytest.mark.parametrize("size", [4096, 1024 * 1024])
def test_tool_media_owned_once_before_frame_publication_and_across_retry(
    tmp_path, kind, mime, size
):
    raw = b"a" * size
    uri = f"data:{mime};base64," + base64.b64encode(raw).decode()
    with started(tmp_path) as (store, sid, run, _):
        outcome = output(uri, kind, mime)

        def save(value):
            store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(value,))

        save(outcome)
        save(outcome)
        [saved] = store.query.get_active_tool_batch(sid, run.run_id).outcomes
        save(saved)
        [ref] = store.resources.list(sid)
        assert ref.internal and ref.name == "tool-media"
        assert saved.result["content"][1] == {
            "type": kind,
            "media_type": mime,
            "resource_id": ref.resource_id,
        }
        with store.resources.open(sid, ref.resource_id) as file:
            assert file.read() == raw
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
            [(stored,)] = db.execute("SELECT result_json FROM tool_outcomes")
            assert len(stored) < 500 and "base64," not in stored
            assert db.execute("SELECT count(*) FROM outcome_resources").fetchone() == (1,)
        conflicting = f"data:{mime};base64," + base64.b64encode(b"b" * size).decode()
        retry = output(conflicting, kind, mime)
        with pytest.raises(ConflictError):
            save(retry)
        with store.resources.open(sid, ref.resource_id) as file:
            assert file.read() == raw
        assert store.resources.list(sid) == [ref]
        assert [m.role for m in store.query.list_messages(sid).messages] == ["assistant"]


@pytest.mark.parametrize(
    "uri",
    [
        "data:image/png;charset=binary;base64,AAH/",
        "data:image/png,%00%01%ff",
        "data:image/png;base64,AAH%2F",
    ],
)
def test_capture_decodes_data_uri_and_preserves_parameters(tmp_path, uri):
    with started(tmp_path) as (store, sid, run, _):
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(output(uri),))
        [ref] = store.resources.list(sid)
        [actual] = store.query.get_active_tool_batch(sid, run.run_id).outcomes
        assert actual.result["content"][1].get("uri_prefix", "data:image/png;base64") == (
            "data:image/png;charset=binary;base64" if "charset" in uri else "data:image/png;base64"
        )
        with store.resources.open(sid, ref.resource_id) as file:
            assert file.read() == b"\x00\x01\xff"


@pytest.mark.parametrize("uri", ["https://media.example/picture.png", "data:image/png;base64,!!!!"])
def test_remote_or_invalid_uri_remains_literal(tmp_path, uri):
    with started(tmp_path) as (store, sid, run, _):
        outcome = output(uri)
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(outcome,))
        assert store.query.get_active_tool_batch(sid, run.run_id).outcomes == (outcome,)
        assert not store.resources.list(sid)


def test_foreign_id_and_failed_publication_leave_the_original_start(tmp_path):
    with started(tmp_path) as (store, sid, run, _):
        uri = "data:image/png;base64,YQ=="
        with pytest.raises(ConflictError):
            store.ledger.commit_tool_batch(
                sid, run, calls=(), outcomes=(output(uri, resource_id="foreign"),)
            )
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
            db.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON outcome_resources BEGIN "
                "SELECT RAISE(ABORT,'publication interrupted'); END"
            )
        with pytest.raises(ConflictError, match="publication interrupted"):
            store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(output(uri),))
        calls = store.query.get_active_tool_batch(sid, run.run_id)
        assert not calls.outcomes and calls.calls[0].started_at and not store.resources.list(sid)
        assert not list((tmp_path / "resources").glob("*"))
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
            db.execute("DROP TRIGGER fail")
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(output(uri),))
        assert len(store.resources.list(sid)) == 1


def test_late_observation_survives_undo_and_transfer_without_reopening_history(tmp_path):
    with started(tmp_path) as (store, sid, run, frame):
        store.ledger.commit_tool_batch(
            sid, run.transition("suspended", suspend_reason="user_input"), calls=(), outcomes=()
        )
        store.ledger.truncate_history(
            sid, before_message_id=frame.message_id, expected_last_id=frame.message_id
        )
        actual = store.query.get_session(sid)
        outcome = output("data:image/png;base64,YQ==")
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(outcome,))
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(outcome,))
        assert (
            store.query.get_session(sid) == actual and not store.query.list_messages(sid).messages
        )
        assert store.query.get_run(sid, run.run_id).termination_reason == "aborted"
        assert store.query.get_active_tool_batch(sid, run.run_id) is None
        [ref] = store.resources.list(sid)
        with pytest.raises(ConflictError, match="no durable start"):
            store.ledger.commit_tool_batch(
                sid, run, calls=(), outcomes=(replace(outcome, tool_call_id="unstarted"),)
            )
        with pytest.raises(ResourceInUseError, match="tool outcome"):
            store.remove_resource(sid, ref.resource_id)
        with (
            store.query.export_session_bundle(sid) as bundle,
            SQLiteStore(tmp_path / "copy") as copy,
        ):
            with ZipFile(bundle) as archive:
                manifest = json.loads(archive.read("manifest.json"))["data"]["records"]
                assert manifest["tool_calls"][0]["status"] == "unknown_outcome"
                assert "base64" not in manifest["tool_outcomes"][0]["result_json"]
                assert archive.read(f"resources/{sid}/{ref.resource_id}/{ref.name}") == b"a"
            bundle.seek(0)
            copy.query.import_session_bundle(bundle)
            with pytest.raises(ResourceInUseError):
                copy.remove_resource(sid, ref.resource_id)
        store.ledger.trash_tree(sid, (sid,))
        with pytest.raises((MissingRecordError, ConflictError)):
            store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(outcome,))
        assert not (tmp_path / "resources" / sid).exists()


@pytest.mark.parametrize("legacy", [True, False])
def test_outcome_and_message_share_the_same_resource_in_one_commit(tmp_path, legacy):
    with started(tmp_path) as (store, sid, run, _):
        value = output("data:image/png;base64,YQ==")
        block = {"type": "tool_result", "tool_call_id": "call", "result": value.result}
        if not legacy:
            block["batch_id"] = "batch"
        frame = MessageRecord("tool_result", [block], turn_id="batch" if legacy else "original")
        store.ledger.commit_tool_batch(
            sid, run, calls=(), outcomes=(value,), complete_batch_id="batch", messages=(frame,)
        )
        [ref] = store.resources.list(sid)
        [_, published] = store.query.list_messages(sid).messages
        assert published.resource_ids == (ref.resource_id,)
        result = published.content[0]["result"]
        assert result["content"][1]["resource_id"] == ref.resource_id
        assert result["resource_refs"] == [ref.resource_id]
        assert "base64" not in json.dumps(result)
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
            assert (
                json.loads(db.execute("SELECT result_json FROM tool_outcomes").fetchone()[0])
                == result
            )


@pytest.mark.parametrize("damage", ["missing_owner", "foreign_id", "embedded"])
def test_archive_requires_owned_tool_media(tmp_path, damage):
    with started(tmp_path) as (store, sid, run, _):
        value = output("data:image/png;base64,YQ==")
        store.ledger.commit_tool_batch(
            sid, run.transition("suspended", suspend_reason="approval"), calls=(), outcomes=(value,)
        )
        with store.query.export_session_bundle(sid) as bundle, ZipFile(bundle) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(entries["manifest.json"])
        tables = manifest["data"]["records"]
        result = json.loads(tables["tool_outcomes"][0]["result_json"])
        if damage == "missing_owner":
            tables["outcome_resources"].clear()
        elif damage == "foreign_id":
            result["content"][1]["resource_id"] = "another-owner"
        else:
            result["content"] = value.result["content"]
        tables["tool_outcomes"][0]["result_json"] = json.dumps(result)
        entries["manifest.json"] = json.dumps(manifest).encode()
        blob = BytesIO()
        with ZipFile(blob, "w") as file:
            for name, data in entries.items():
                file.writestr(name, data)
        blob.seek(0)
        with SQLiteStore(tmp_path / "copy") as copy, pytest.raises(InvalidBundleError):
            copy.query.import_session_bundle(blob)

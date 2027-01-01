import io
import json
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.app.sessions.inputs import input_message
from ouro.kernel.context import ModelRequestHeader
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.errors import ConflictError, InvalidBundleError, MissingRecordError
from ouro.kernel.message import MessageMeta, MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import (
    ActiveMode,
    ModeMutation,
    QueuedInput,
    SessionListQuery,
    SessionMeta,
    SessionToolGrant,
    SessionUiMeta,
)
from ouro.kernel.task import AgentTaskTarget, TaskRecord
from ouro.kernel.tool import ToolCallRecord, ToolOutcomeRecord
from ouro.kernel.usage import UsageEntry


@pytest.mark.parametrize("withdraw", [False, True])
def test_deleted_upload_in_old_input_receipt_can_round_trip(store, sid, tmp_path, withdraw):
    ref = store.resources.put(sid, io.BytesIO(b"x"), name="note", media_type="text/plain")
    item = QueuedInput({"text": "check", "resource_ids": [ref.resource_id]})
    store.ledger.enqueue_input(sid, item)
    if withdraw:
        message = input_message(item)
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(item.input_id,), messages=(message,)
        )
        store.ledger.finish_run(sid, run.transition("completed"))
        store.ledger.truncate_history(
            sid, before_message_id=message.message_id, expected_last_id=message.message_id
        )
    else:
        assert store.ledger.cancel_queued_input(sid, item.input_id)
    assert store.remove_resource(sid, ref.resource_id)
    receipt = store.query.input_receipt(sid, item.input_id)
    with store.query.export_session_bundle(sid) as bundle, SQLiteStore(tmp_path / "copy") as copy:
        copy.query.import_session_bundle(bundle)
        assert copy.query.input_receipt(sid, item.input_id) == receipt
        assert copy.resources.list(sid) == []


def test_import_stages_bytes_without_blocking_writers_and_rechecks_skip(tmp_path, monkeypatch):
    from ouro.adapters.sqlite import archive

    with SQLiteStore(tmp_path / "source") as source, SQLiteStore(tmp_path / "dest") as dest:
        source.ledger.create_session(SessionMeta("s"), SessionUiMeta("incoming"))
        source.resources.put("s", io.BytesIO(b"new"), name="file", media_type="text/plain")
        with (
            source.query.export_session_bundle("s") as bundle,
            SQLiteStore(tmp_path / "dest") as other,
        ):
            transfer = archive._transfer

            def concurrent_write(*args):
                other.ledger.create_session(SessionMeta("s"), SessionUiMeta("local"))
                return transfer(*args)

            monkeypatch.setattr(archive, "_transfer", concurrent_write)
            assert dest.import_sessions(bundle, (), replace=False).counts == (0, 1, 0)
            assert dest.query.get_session("s").ui.title == "local"
            assert not (tmp_path / "dest" / "resources" / "s").exists()


def test_portable_tree_roundtrip_from_child_without_host_or_source_files(tmp_path):
    payload = b"media" * 32_000
    with SQLiteStore(tmp_path / "source") as source:
        root = SessionMeta()
        sid = root.session_id
        source.ledger.create_session(root, SessionUiMeta("root"))
        run = source.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        link = DelegationRecord(
            sid,
            sid,
            run.run_id,
            "key",
            "read",
            {"agent_id": "reader", "name": "Reader", "description": "read"},
            child_session_id="child",
        )
        source.delegations.create_delegation(link)
        child = SessionMeta("child", "subagent", sid, sid, link.delegation_id)
        source.ledger.create_session(
            child, SessionUiMeta("child"), QueuedInput({"instructions": "frozen"})
        )
        resource = source.resources.put(
            sid, io.BytesIO(payload), name="media.png", media_type="image/png"
        )
        duplicate = source.resources.put(
            "child", io.BytesIO(payload), name="same.png", media_type="image/png"
        )
        mode = ActiveMode("custom", "absent-owner", "a", "behavior", {"private": [1, 2]})
        message = MessageRecord(
            "user",
            [{"type": "image", "resource_id": resource.resource_id}],
            resource_ids=(resource.resource_id,),
        )
        header = ModelRequestHeader("h", "absent-model")
        source.ledger.commit_turn_step(
            sid,
            run,
            messages=(message,),
            mode_updates=(ModeMutation("custom", None, mode),),
            request_header=header,
        )
        with pytest.raises(ConflictError):
            source.query.export_session_bundle("child")
        call = ToolCallRecord(
            "batch", "call", 1, "Unavailable", status="completed", started_at=run.created_at
        )
        outcome = ToolOutcomeRecord("batch", "call", 1, {"done": True})
        wait = ToolCallRecord(
            "batch", "wait", 2, "AskUser", status="waiting_user", interaction={"question": "go?"}
        )
        source.ledger.commit_tool_batch(
            sid,
            run.transition("suspended", suspend_reason="user_input"),
            calls=(call, wait),
            outcomes=(outcome,),
        )
        source.usage.record_usage(UsageEntry("h", "p", "m", 1, 2, sid, run.run_id, sid))
        source.tasks.create_task(
            TaskRecord(
                "task",
                TaskSchedule("daily", datetime.now(UTC)),
                AgentTaskTarget("prompt", "/w", "m"),
            )
        )
        with source.query.export_session_bundle("child") as archive:
            file = archive.read()
        assert len(list((tmp_path / "source" / "resources").glob("*/*/*"))) == 2
    with SQLiteStore(tmp_path / "target") as restored:
        assert restored.query.import_session_bundle(io.BytesIO(file)) == root
        assert restored.query.get_session(sid).modes.modes == (mode,)
        latest = restored.query.get_latest_request(sid)
        assert latest is not None and latest.header == header
        assert restored.query.get_session("child").meta == child
        assert restored.query.list_queued_inputs("child")[0].payload == {"instructions": "frozen"}
        assert restored.delegations.get_delegation(link.delegation_id) == link
        assert restored.resources.list("child") == [duplicate]
        with restored.resources.open(sid, resource.resource_id) as media:
            assert media.read() == payload
        assert restored.query.list_messages(sid).messages[0].resource_ids == (resource.resource_id,)
        batch = restored.query.get_active_tool_batch(sid, run.run_id)
        assert batch is not None
        assert [batch.recovery_state(c) for c in batch.calls] == ["observed", "waiting"]
        assert restored.usage.query_session_tree_usage(sid).requests == 0
        assert restored.tasks.list_tasks() == []
        with pytest.raises(ConflictError):
            restored.query.import_session_bundle(io.BytesIO(file))
        assert len(restored.query.list_sessions(SessionListQuery())) == 2


@pytest.mark.parametrize(
    "damage",
    [
        "budget_field",
        "budget_type",
        "budget_flag",
        "budget_time",
        "checkpoint_field",
        "checkpoint_type",
        "checkpoint_phase",
        "checkpoint_flag",
        "checkpoint_activation",
        "checkpoint_counter",
        "checkpoint_id",
        "checkpoint_submission",
        "failed_empty_host",
        "notice_type",
        "notice_length",
        "unsafe_filename",
        "cross_tree",
        "reserved_child",
        "missing_resource",
        "head",
        "schema",
        "foreign_key",
        "mode_version",
        "mode_snapshot",
        "usage_binding_orphan",
        "timestamp",
        "kind",
    ],
)
def test_rejected_archive_leaves_no_sessions_or_resources(tmp_path, damage):
    with SQLiteStore(tmp_path / "source") as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        resource = store.resources.put(
            sid, io.BytesIO(b"content"), name="local", media_type="x/test"
        )
        msg = MessageRecord("user", "see attachment", resource_ids=(resource.resource_id,))
        run = store.ledger.start_run(sid, RunRecord(sid, 0), messages=(msg,), consumed_input_ids=())
        if damage == "reserved_child":
            store.delegations.create_delegation(
                DelegationRecord(
                    sid,
                    sid,
                    run.run_id,
                    "key",
                    "read",
                    {"agent_id": "reader", "name": "Reader", "description": "Read files"},
                    child_session_id="outside",
                )
            )
        if damage.startswith("notice") or damage == "failed_empty_host":
            call = ToolCallRecord(
                "batch", "call", 1, "Example", status="completed", started_at=run.created_at
            )
            store.ledger.commit_tool_batch(
                sid,
                run,
                calls=(call,),
                outcomes=(call.outcome({"content": "ok"}),),
            )
            store.ledger.commit_tool_batch(
                sid, run, calls=(), outcomes=(), complete_batch_id="batch"
            )
        store.ledger.finish_run(sid, run.transition("completed"))
        with store.query.export_session_bundle(sid) as bundle, ZipFile(bundle) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(files["manifest.json"])
    records = manifest["data"]["records"]
    entry = f"resources/{sid}/{resource.resource_id}/{resource.name}"
    if damage.startswith("budget"):
        records["runs"][0]["budget_json"] = json.dumps(
            {
                "budget_field": {"unknown": 1},
                "budget_type": {"max_model_rounds": "1"},
                "budget_flag": {"max_input_tokens": True},
                "budget_time": {"max_elapsed_seconds": 0},
            }[damage]
        )
    elif damage.startswith("checkpoint"):
        records["runs"][0]["checkpoint_json"] = json.dumps(
            {
                "checkpoint_field": {"unknown": 1},
                "checkpoint_type": {"rounds": "oops"},
                "checkpoint_phase": {"phase": "outside"},
                "checkpoint_flag": {"automatic": 1},
                "checkpoint_activation": {"mode_activations": [1]},
                "checkpoint_counter": {"next_index": -1},
                "checkpoint_id": {"provider_id": 7},
                "checkpoint_submission": {"submission": []},
            }[damage]
        )
    elif damage == "failed_empty_host":
        records["tool_calls"][0].update(status="failed", host_json="{}")
        records["tool_outcomes"].clear()
    elif damage.startswith("notice"):
        records["tool_outcomes"][0]["notice"] = 99 if damage == "notice_type" else "x" * 513
    elif damage == "unsafe_filename":
        records["session_resources"][0]["name"] = "../other.txt"
        files[f"resources/{sid}/{resource.resource_id}/../other.txt"] = files.pop(entry)
    elif damage == "cross_tree":
        records["messages"][0]["session_id"] = "outside"
    elif damage == "missing_resource":
        del files[entry]
    elif damage == "head":
        records["sessions"][0]["last_message_id"] = None
    elif damage == "schema":
        del records["runs"][0]["status"]
    elif damage == "foreign_key":
        records["message_resources"][0]["resource_id"] = "missing"
    elif damage.startswith("mode_"):
        mode = {"mode_id": "m", "owner_id": "o", "activation_id": "a"}
        snapshots = {
            "mode_snapshot": [{"mode_id": "broken"}],
            "mode_version": [mode],
        }
        version = "invalid" if damage == "mode_version" else 1
        records["mode_versions"].append(
            {"session_id": sid, "version": version, "modes_json": json.dumps(snapshots[damage])}
        )
        records["sessions"][0]["mode_version"] = version
    elif damage == "usage_binding_orphan":
        records["usage_bindings"].append(
            {"session_id": sid, "request_id": "missing_req", "binding": "goal"}
        )
    elif damage == "timestamp":
        records["runs"][0]["created_at"] = "yesterday"
    elif damage == "kind":
        manifest["kind"] = "skills"
    files["manifest.json"] = json.dumps(manifest).encode()
    corrupted = io.BytesIO()
    with ZipFile(corrupted, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    with SQLiteStore(tmp_path / "target") as target:
        if damage == "reserved_child":
            target.ledger.create_session(SessionMeta("outside"), SessionUiMeta())
        before = target.query.list_sessions(SessionListQuery())
        with pytest.raises(InvalidBundleError):
            target.query.import_session_bundle(corrupted)
        assert target.query.list_sessions(SessionListQuery()) == before
        assert list((tmp_path / "target" / "resources").glob("*")) == []


def test_materialization_reads_current_bytes_and_requires_session_ownership(store, sid, tmp_path):
    ref = store.resources.put(
        sid, io.BytesIO(b"first"), name="file", media_type="application/octet-stream"
    )
    (tmp_path / "resources" / sid / ref.resource_id / ref.name).write_bytes(b"longer content")
    with store.resources.open(sid, ref.resource_id) as stream:
        assert stream.read() == b"longer content"
    assert store.resources.list(sid)[0].size == len(b"longer content")
    with pytest.raises(MissingRecordError), store.resources.open("other", ref.resource_id):
        pass


def test_same_name_uploads_keep_independent_editable_files(store, sid, tmp_path):
    name = "项目 报告.v2.xlsx"
    first, second = (
        store.resources.put(sid, io.BytesIO(data), name=name, media_type="application/octet-stream")
        for data in (b"first", b"second")
    )
    folder = tmp_path / "resources" / sid
    first_file = folder / first.resource_id / name
    second_file = folder / second.resource_id / name
    assert first_file.read_bytes() == b"first"
    assert second_file.read_bytes() == b"second"
    second_file.write_bytes(b"edited")
    assert store.remove_resource(sid, first.resource_id)
    assert not first_file.parent.exists()
    with store.query.export_session_bundle(sid) as bundle, SQLiteStore(tmp_path / "copy") as copy:
        copy.query.import_session_bundle(bundle)
        [restored] = copy.resources.list(sid)
        assert restored.name == name and restored.size == len(b"edited")
        assert (
            tmp_path / "copy" / "resources" / sid / second.resource_id / name
        ).read_bytes() == b"edited"


def test_failure_publishing_second_file_rolls_back_whole_tree(tmp_path, monkeypatch):
    from ouro.adapters.sqlite import resources

    with SQLiteStore(tmp_path / "source") as store:
        root = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta
        for data in (b"one", b"two"):
            store.resources.put(
                root.session_id, io.BytesIO(data), name="attachment", media_type="binary"
            )
        with store.query.export_session_bundle(root.session_id) as bundle:
            payload = bundle.read()
    with SQLiteStore(tmp_path / "target") as restored:
        replace_file = resources.os.replace
        count = 0

        def fail_on_second(source, target):
            nonlocal count
            count += 1
            if count == 2:
                raise OSError("volume full")
            replace_file(source, target)

        with monkeypatch.context() as m:
            m.setattr(resources.os, "replace", fail_on_second)
            with pytest.raises(OSError, match="volume full"):
                restored.query.import_session_bundle(io.BytesIO(payload))
        assert restored.query.list_sessions(SessionListQuery()) == []
        assert list((tmp_path / "target" / "resources").iterdir()) == []
        assert restored.query.import_session_bundle(io.BytesIO(payload)) == root


def test_identical_uploads_remain_independent_while_a_reader_holds_one_open(store, sid):
    other = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
    first = store.resources.put(sid, io.BytesIO(b"data"), name="a", media_type="binary")
    with store.resources.open(sid, first.resource_id) as stream:
        second = store.resources.put(other, io.BytesIO(b"data"), name="b", media_type="binary")
        with store.resources.open(other, second.resource_id) as independent:
            assert independent.name != stream.name
            assert independent.read() == b"data"
        assert stream.read() == b"data"


def test_multi_tree_import_selection_skip_and_atomic_replacement(tmp_path):
    with SQLiteStore(tmp_path / "source") as source:
        a = source.ledger.create_session(SessionMeta(), SessionUiMeta("first")).meta
        b = source.ledger.create_session(SessionMeta(), SessionUiMeta("second")).meta
        with source.export_sessions(())[0] as bundle, SQLiteStore(tmp_path / "target") as target:
            assert target.import_sessions(bundle, (b.session_id,), replace=False).counts == (
                1,
                0,
                0,
            )
            bundle.seek(0)
            assert target.import_sessions(bundle, (), replace=False).counts == (1, 1, 0)
            target.ledger.update_metadata(a.session_id, ui={"title": "local"})
            run = target.ledger.start_run(
                b.session_id, RunRecord(b.session_id, 0), messages=(), consumed_input_ids=()
            )
            grant = SessionToolGrant({"identity": "ouro.host/tools/Write"}, None, str(tmp_path))
            target.ledger.commit_tool_batch(
                b.session_id, run, calls=(), outcomes=(), tool_grant=grant
            )
            bundle.seek(0)
            with pytest.raises(ConflictError):
                target.import_sessions(bundle, (), replace=True)
            assert target.query.get_session(b.session_id).tool_grants == (grant,)
            assert target.query.get_session(a.session_id).ui.title == "local"
            target.ledger.finish_run(b.session_id, run.transition("completed"), messages=())
            bundle.seek(0)
            assert target.import_sessions(bundle, (), replace=True).counts == (2, 0, 2)
            assert target.query.get_session(a.session_id).ui.title == "first"
            assert not target.query.get_session(b.session_id).tool_grants


def test_archive_cannot_claim_an_active_draft(tmp_path):
    with SQLiteStore(tmp_path / "source") as source, SQLiteStore(tmp_path / "home") as home:
        source.ledger.create_session(SessionMeta("reserved"), SessionUiMeta())
        draft = home.resources.put(
            "reserved", io.BytesIO(b"draft"), name="note", media_type="text/plain", prepared=True
        )
        with source.query.export_session_bundle("reserved") as bundle:
            with pytest.raises(ConflictError, match="prepared uploads"):
                home.import_sessions(bundle, (), replace=True)
        assert not home.query.list_sessions(SessionListQuery())
        with home.resources.open("reserved", draft.resource_id, prepared=True) as stored:
            assert stored.read() == b"draft"


def test_failed_archive_replacement_restores_edited_file_and_metadata(tmp_path, monkeypatch):
    from ouro.adapters.sqlite import archive

    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta("original")).meta.session_id
        ref = store.resources.put(sid, io.BytesIO(b"first"), name="note", media_type="text/plain")
        path = tmp_path / "resources" / sid / ref.resource_id / ref.name
        with store.query.export_session_bundle(sid) as bundle:
            path.write_bytes(b"edited")
            store.ledger.update_metadata(sid, ui={"title": "current"})

            def fail_publish(source, target, rollback):
                assert not target.exists()
                raise OSError("volume full")

            with monkeypatch.context() as patch:
                patch.setattr(archive, "publish_content", fail_publish)
                with pytest.raises(OSError, match="volume full"):
                    store.import_sessions(bundle, (), replace=True)
            assert store.query.get_session(sid).ui.title == "current"
            assert path.read_bytes() == b"edited"
            bundle.seek(0)
            assert store.import_sessions(bundle, (), replace=True).counts == (1, 0, 1)
            assert path.read_bytes() == b"first"
            assert store.query.get_session(sid).ui.title == "original"


def test_receipt_forks_with_remapped_identity_and_truncates_with_input(store, sid):
    from ouro.kernel.session import SessionFork

    item = QueuedInput({"text": "original"})
    store.ledger.enqueue_input(sid, item)
    notice = MessageRecord("harness", "preview", meta=MessageMeta(input_receipt_for=item.input_id))
    body = input_message(item)
    run = store.ledger.start_run(
        sid, RunRecord(sid, 0), consumed_input_ids=(item.input_id,), messages=(notice, body)
    )
    store.ledger.finish_run(sid, run.transition("completed"))
    branch = store.ledger.create_session(
        SessionMeta(), SessionUiMeta(), fork=SessionFork(sid, None)
    ).meta.session_id
    copied, owner = store.query.list_messages(branch).messages
    assert copied.meta.input_receipt_for == owner.input_id != item.input_id
    for target, head in ((sid, body), (branch, owner)):
        store.ledger.truncate_history(
            target, before_message_id=head.message_id, expected_last_id=head.message_id
        )
        assert not store.query.list_messages(target).messages

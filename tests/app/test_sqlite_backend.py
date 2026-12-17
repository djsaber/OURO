from io import BytesIO

from ouro.adapters.sqlite import SQLiteStore
from ouro.bootstrap import build_engine
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionFork, SessionListQuery, SessionMeta, SessionUiMeta
from tests.app.test_engine_extensions import session


async def test_engine_publishes_its_terminal_state_after_the_sqlite_commit(tmp_path):
    async with build_engine(tmp_path) as engine:
        sid = await session(engine, "hello from sqlite")
        with engine.sessions.observe(sid) as sub:
            run = await engine.serve_one()
            assert run.status == "completed", run.error
            states = []
            while not sub.empty():
                event = sub.get_nowait()
                if event.kind == "state":
                    states.append(event.payload)
            assert states[-1]["active_run_id"] is None and states[-1]["status"] == "idle"
    with SQLiteStore(tmp_path) as store:
        assert store.query.get_run(sid, run.run_id).status == "completed"
        messages = store.query.list_messages(sid).messages
        assert [m.role for m in messages] == ["user", "assistant"]
        assert messages[0].text == "hello from sqlite"


def test_branch_and_source_recycle_their_own_resource_directories(tmp_path):
    with SQLiteStore(tmp_path) as store:
        source = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        ref = store.resources.put(
            source, BytesIO(b"portable blob"), name="attachment.txt", media_type="text/plain"
        )
        message = MessageRecord("user", "branch this", resource_ids=(ref.resource_id,))
        run = store.ledger.start_run(
            source, RunRecord(source, 0), messages=(message,), consumed_input_ids=()
        )
        store.ledger.finish_run(source, run.transition("completed"))
        branch = store.ledger.create_session(
            SessionMeta(), SessionUiMeta(), fork=SessionFork(source, message.message_id, "branch")
        ).meta.session_id
        assert store.resources.list(branch) == [ref]
        branch_file = tmp_path / "resources" / branch / ref.resource_id / ref.name
        branch_file.write_bytes(b"edited")
        recycled = store.ledger.trash_tree(branch, (branch,))
        trash = tmp_path / "trash" / "sessions"
        assert not branch_file.parent.parent.exists()
        saved = trash / recycled.trash_id / "resources" / branch / ref.resource_id / ref.name
        assert saved.read_bytes() == b"edited"
        with store.resources.open(source, ref.resource_id) as content:
            assert content.read() == b"portable blob"
        discarded = store.ledger.trash_tree(source, (source,))
        assert not (tmp_path / "resources" / source).exists()
        assert (
            trash / discarded.trash_id / "resources" / source / ref.resource_id / ref.name
        ).read_bytes() == b"portable blob"
        assert not store.query.list_sessions(SessionListQuery(archived=None))

import io
import json
import sqlite3
from contextlib import closing

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.adapters.sqlite.trash import iter_trashed_rows
from ouro.kernel.errors import ConflictError, TreeMembershipChanged
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionListQuery, SessionMeta, SessionUiMeta


def test_tree_membership_and_failed_publication_preserve_all_facts(tmp_path):
    with SQLiteStore(tmp_path) as store:
        for sid in ("root", "side", "independent"):
            store.ledger.create_session(SessionMeta(sid), SessionUiMeta(sid))
        with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
            db.execute("INSERT INTO session_lineage VALUES ('side','root','side',NULL,NULL,0,0)")
            db.execute(
                "INSERT INTO session_lineage VALUES ('independent','root','branch',NULL,NULL,0,0)"
            )
        selection = SessionListQuery(tree_of="root", archived=None)
        members = sorted(s.session_id for s in store.query.list_sessions(selection))
        assert members == ["root", "side"]
        with pytest.raises(TreeMembershipChanged):
            store.ledger.trash_tree("root", ("root",))
        ref = store.resources.put(
            "side", io.BytesIO(b"receipt"), name="result", media_type="text/plain"
        )
        with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
            db.execute(
                "CREATE TRIGGER refuse BEFORE DELETE ON sessions "
                "BEGIN SELECT RAISE(ABORT,'busy'); END;"
            )
        with pytest.raises(ConflictError):
            store.ledger.trash_tree("root", tuple(members))
        assert store.query.get_session("side").ui.title == "side"
        with store.resources.open("side", ref.resource_id) as blob:
            assert blob.read() == b"receipt"
        assert not list((tmp_path / "trash" / "sessions").iterdir())
        with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
            assert db.execute("SELECT count(*) FROM trash_trees").fetchone() == (0,)
            db.execute("DROP TRIGGER refuse")
        tree = store.ledger.trash_tree("root", tuple(members))
        assert tree.session_ids == tuple(members)
        assert [row.session_id for row in store.query.list_sessions(SessionListQuery())] == [
            "independent"
        ]
        trash = tmp_path / "trash" / "sessions" / tree.trash_id
        media = trash / "resources" / "side" / ref.resource_id / ref.name
        assert not (tmp_path / "resources" / "side").exists()
        assert media.read_bytes() == b"receipt"
        with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
            session_rows = [row for _, row in iter_trashed_rows(db, tree.trash_id, "sessions")]
            assert {row["session_id"] for row in session_rows} == set(members)


def test_metadata_updates_both_groups_atomically(tmp_path):
    with SQLiteStore(tmp_path) as store:
        store.ledger.create_session(SessionMeta("a"), SessionUiMeta())
        view = store.ledger.update_metadata("a", meta={"workspace": "/work"}, ui={"title": "Work"})
        assert (view.meta.workspace, view.ui.title) == ("/work", "Work")
        with pytest.raises(ValueError, match="unsupported UI metadata field"):
            store.ledger.update_metadata("a", meta={"workspace": "/other"}, ui={"reasoning": {}})
        assert store.query.get_session("a") == view


def test_trash_chunks_large_tables_and_isolates_oversized_rows_in_order(tmp_path):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta("Bulk")).meta.session_id
        oversized = "Z" * (140 * 1024)
        messages = (
            *(MessageRecord("user", f"m{i:04d} " + "x" * 1024) for i in range(180)),
            MessageRecord("assistant", oversized),
            *(MessageRecord("user", f"tail{i:02d} " + "y" * 1024) for i in range(20)),
        )
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
        )
        store.ledger.finish_run(sid, run.transition("completed"))
        trashed = store.ledger.trash_tree(sid, (sid,))
    with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
        chunks = db.execute(
            "SELECT position,records_json FROM trash_records "
            "WHERE trash_id=? AND table_name='messages' ORDER BY position",
            (trashed.trash_id,),
        ).fetchall()
        assert 2 < len(chunks) < 20
        parsed_chunks = [json.loads(payload) for _, payload in chunks]
        assert any(
            len(chunk) == 1 and chunk[0]["text_content"] == oversized for chunk in parsed_chunks
        )
        restored = [row for _, row in iter_trashed_rows(db, trashed.trash_id, "messages")]
        assert [row["message_id"] for row in restored] == [m.message_id for m in messages]

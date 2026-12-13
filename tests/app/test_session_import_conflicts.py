from io import BytesIO

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.bootstrap import build_engine
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.transfer.archive import DataTransferError
from tests.transfer.test_data_transfer import transfer
from tests.transfer.transfer_data import create_session, session_titles


def tree(home, title, child):
    with SQLiteStore(home) as store:
        root = SessionMeta("ses_root")
        store.ledger.create_session(root, SessionUiMeta(title))
        run = store.ledger.start_run(
            "ses_root", RunRecord("ses_root", 0), consumed_input_ids=(), messages=()
        )
        link = DelegationRecord(
            "ses_root",
            "ses_root",
            run.run_id,
            "review",
            "Review",
            {"agent_id": "review", "name": "Review", "description": "Review changes"},
            child_session_id=child,
        )
        store.delegations.create_delegation(link)
        store.ledger.create_session(
            SessionMeta(child, "subagent", "ses_root", "ses_root", link.delegation_id),
            SessionUiMeta(title),
        )
        store.ledger.finish_run("ses_root", run.transition("completed"), messages=())
        return link


async def test_replace_requires_offline_home_but_skip_remains_available(tmp_path):
    source, target, path = tmp_path / "source", tmp_path / "target", tmp_path / "sessions.zip"
    create_session(source, "s", "incoming")
    create_session(target, "s", "local")
    transfer(source, "export", "sessions", path)
    async with build_engine(target) as engine:
        assert transfer(target, "import", "sessions", path).skipped == 1
        with pytest.raises(DataTransferError, match="Stop the engine"):
            transfer(target, "import", "sessions", path, replace=True)
        assert engine.sessions.get("s").ui.title == "local"
    assert transfer(target, "import", "sessions", path, replace=True).replaced == 1
    assert session_titles(target) == {"s": "incoming"}


def test_skip_and_replace_operate_on_complete_trees(tmp_path):
    source, target, path = tmp_path / "source", tmp_path / "target", tmp_path / "sessions.zip"
    incoming = tree(source, "Incoming", "ses_new")
    create_session(source, "ses_fresh")
    original = tree(target, "Original", "ses_old")
    create_session(target, "ses_unrelated")
    transfer(source, "export", "sessions", path)
    with SQLiteStore(target) as store:
        before = store.query.get_session("ses_root")
        unrelated = store.query.get_session("ses_unrelated")
        skipped = transfer(target, "import", "sessions", path)
        assert (skipped.count, skipped.skipped, skipped.replaced) == (1, 2, 0)
        assert store.query.get_session("ses_root") == before
        assert store.delegations.list_delegations("ses_root") == [original]
        result = transfer(target, "import", "sessions", path, ids=("ses_new",), replace=True)
        assert (result.count, result.skipped, result.replaced) == (2, 0, 2)
        assert result.restart_required
        assert store.query.get_session("ses_unrelated") == unrelated
        assert store.delegations.list_delegations("ses_root") == [incoming]
        assert session_titles(target) == {
            "ses_root": "Incoming",
            "ses_new": "Incoming",
            "ses_fresh": "New conversation",
            "ses_unrelated": "New conversation",
        }


@pytest.mark.parametrize("busy", ["ses_root", "ses_old"])
def test_replacement_rejects_busy_tree_but_skip_succeeds(tmp_path, busy):
    source, target, path = tmp_path / "source", tmp_path / "target", tmp_path / "sessions.zip"
    tree(source, "Incoming", "ses_new")
    original = tree(target, "Original", "ses_old")
    transfer(source, "export", "sessions", path)
    with SQLiteStore(target) as store:
        run = store.ledger.start_run(busy, RunRecord(busy, 0), consumed_input_ids=(), messages=())
        assert transfer(target, "import", "sessions", path).skipped == 2
        with pytest.raises(DataTransferError, match="active work"):
            transfer(target, "import", "sessions", path, replace=True)
        assert store.query.get_run(busy, run.run_id) == run
        assert store.delegations.list_delegations("ses_root") == [original]
        assert session_titles(target) == {"ses_root": "Original", "ses_old": "Original"}
        store.ledger.finish_run(busy, run.transition("completed"), messages=())
    assert transfer(target, "import", "sessions", path, replace=True).count == 2


def test_replacement_rejects_identity_owned_by_other_tree(tmp_path):
    source, target, path = tmp_path / "source", tmp_path / "target", tmp_path / "sessions.zip"
    create_session(source, "ses_old")
    tree(target, "Original", "ses_old")
    transfer(source, "export", "sessions", path)
    with pytest.raises(DataTransferError, match="different tree"):
        transfer(target, "import", "sessions", path, replace=True)
    assert session_titles(target) == {"ses_root": "Original", "ses_old": "Original"}


def test_replacement_publication_failure_restores_original_tree(tmp_path, monkeypatch):
    from ouro.adapters.sqlite import archive

    source, target, path = tmp_path / "source", tmp_path / "target", tmp_path / "sessions.zip"
    tree(source, "Incoming", "ses_new")
    original = tree(target, "Original", "ses_old")
    with SQLiteStore(source) as store:
        store.resources.put("ses_new", BytesIO(b"new"), name="media", media_type="binary")
    with SQLiteStore(target) as store:
        ref = store.resources.put("ses_old", BytesIO(b"original"), name="old", media_type="binary")
    transfer(source, "export", "sessions", path)

    def fail_publication(path, target, rollback):
        raise OSError("volume full")

    monkeypatch.setattr(archive, "publish_content", fail_publication)
    with pytest.raises(DataTransferError, match="could not import"):
        transfer(target, "import", "sessions", path, replace=True)
    with SQLiteStore(target) as store:
        assert store.delegations.list_delegations("ses_root") == [original]
        assert session_titles(target) == {"ses_root": "Original", "ses_old": "Original"}
        with store.resources.open("ses_old", ref.resource_id) as content:
            assert content.read() == b"original"

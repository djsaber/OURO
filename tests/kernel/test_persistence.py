import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError
from ouro.kernel.session import ActiveMode, ModeMutation, SessionMeta, SessionUiMeta


def test_active_mode_and_its_revision_survive_reopen_and_reject_duplicate_acquisition(tmp_path):
    with SQLiteStore(tmp_path) as store:
        session = store.ledger.create_session(SessionMeta(), SessionUiMeta())
        sid = session.meta.session_id
        active = ActiveMode("plan", "owner", "activation", state={"step": "review"})
        mutation = ModeMutation("plan", None, active)
        store.ledger.commit_mode_change(sid, (mutation,), expected_epoch=0)
    with SQLiteStore(tmp_path) as store:
        assert store.query.get_session(sid).modes.modes == (active,)
        with pytest.raises(ConflictError, match="stale mode"):
            store.ledger.commit_mode_change(sid, (mutation,), expected_epoch=0)
        assert store.query.get_session(sid).modes.modes == (active,)

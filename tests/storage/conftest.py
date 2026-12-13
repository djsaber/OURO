import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import SessionMeta, SessionUiMeta


@pytest.fixture
def store(tmp_path):
    with SQLiteStore(tmp_path) as opened:
        yield opened


@pytest.fixture
def sid(store):
    return store.ledger.create_session(SessionMeta(), SessionUiMeta("A session")).meta.session_id

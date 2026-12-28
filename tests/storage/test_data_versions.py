import sqlite3
from contextlib import closing

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import SessionMeta, SessionUiMeta


@pytest.mark.parametrize(
    ("version", "application"),
    [
        (0, 0),
        (1, 1330991695),
        (3, 1330991695),
        (88, 1330991695),
        (4, 1330991695),
        (5, 1330991695),
        (6, 1330991695),
        (7, 1330991695),
        (8, 1330991695),
        (9, 1330991695),
        (10, 1330991695),
        (11, 42),
    ],
)
def test_foreign_or_unrecognized_database_is_preserved_before_publication(
    tmp_path, version, application
):
    database = tmp_path / "ouro.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE notes (text TEXT)")
        connection.execute("INSERT INTO notes VALUES ('keep')")
        connection.execute(f"PRAGMA user_version={version}")
        connection.execute(f"PRAGMA application_id={application}")
    before = database.read_bytes()
    with pytest.raises(ValueError, match="unrecognized ouro.db"):
        SQLiteStore(tmp_path)
    assert database.read_bytes() == before


def test_current_store_reopens_without_converting_data(tmp_path):
    with SQLiteStore(tmp_path) as store:
        session = store.ledger.create_session(SessionMeta(), SessionUiMeta("Current"))
    with SQLiteStore(tmp_path) as reopened:
        entry = reopened.query.get_session(session.meta.session_id)
        assert entry.ui == session.ui and entry.meta == session.meta

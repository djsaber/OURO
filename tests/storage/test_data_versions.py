import sqlite3
from contextlib import closing

import pytest

from ouro.adapters.sqlite import SQLiteStore


@pytest.mark.parametrize(
    ("version", "application"),
    [
        (0, 0),
        (10, 1330991695),
        (11, 1330991695),
        (12, 1330991695),
        (13, 1330991695),
        (14, 42),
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

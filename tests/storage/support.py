import json
import sqlite3


def trashed_rows(db: sqlite3.Connection, trash_id: str, table: str) -> list[dict]:
    chunks = db.execute(
        "SELECT records_json FROM trash_records "
        "WHERE trash_id=? AND table_name=? ORDER BY position",
        (trash_id, table),
    )
    return [row for (payload,) in chunks for row in json.loads(payload)]

"""Seed and inspect durable session records across independent host processes."""

from pathlib import Path

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import SessionListQuery, SessionMeta, SessionUiMeta


def create_session(home: Path, session_id: str, title: str | None = None) -> None:
    with SQLiteStore(home) as store:
        store.ledger.create_session(SessionMeta(session_id=session_id), SessionUiMeta(title=title))


def session_titles(home: Path) -> dict[str, str]:
    with SQLiteStore(home) as store:
        return {
            row.session_id: row.title
            for row in store.query.list_sessions(SessionListQuery(archived=None))
        }

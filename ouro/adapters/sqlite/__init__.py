from pathlib import Path
from typing import BinaryIO, Self

from ouro.kernel.ports.storage import (
    DelegationStorePort,
    SessionLedgerPort,
    SessionQueryPort,
    TaskStorePort,
    UsageLedgerPort,
)

from . import archive
from .database import Database
from .delegations import Delegations
from .ledger import SessionLedger
from .query import SessionQueries
from .resources import Resources
from .tasks import Tasks
from .usage import UsageLedger


class SQLiteStore:
    """Open the storage ports on one OURO home. Close the store after its consumers stop."""

    def __init__(self, home: Path | None = None) -> None:
        self._db = Database(Path.home() / ".ouro" if home is None else home)
        self.ledger: SessionLedgerPort = SessionLedger(self._db)
        self.query: SessionQueryPort = SessionQueries(self._db)
        self.delegations: DelegationStorePort = Delegations(self._db)
        self.tasks: TaskStorePort = Tasks(self._db)
        self.usage: UsageLedgerPort = UsageLedger(self._db)
        self.resources = Resources(self._db)

    def export_items(self) -> tuple[tuple[str, str], ...]:
        with self._db.transaction() as db:
            return tuple(
                (row[0], row[1])
                for row in db.execute(
                    "SELECT session_id,title FROM sessions WHERE kind='primary' "
                    "ORDER BY pinned DESC,updated_at DESC,session_id"
                )
            )

    def export_sessions(self, identities: tuple[str, ...]) -> tuple[BinaryIO, int]:
        return archive.export_selection(self._db, identities)

    def import_sessions(
        self, bundle: BinaryIO, identities: tuple[str, ...], *, replace: bool
    ) -> archive.SessionImport:
        return archive.import_selection(
            self._db, bundle, identities, "replace" if replace else "skip"
        )

    def remove_resource(self, session_id: str, resource_id: str) -> bool:
        return self.resources.remove(session_id, resource_id)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ouro.application.contracts.base import ApplicationDTO, Diagnostic
from ouro.transfer.archive import (
    DATA_KINDS,
    ArchiveManifest,
    DataKind,
    DataTransferError,
    read_archive,
    read_archive_index,
    write_archive,
)

if TYPE_CHECKING:
    from ouro.application.transfer.sessions import SessionTransferService

TransferAction = Literal["export", "import"]


class DataTransferRequest(ApplicationDTO):
    action: TransferAction
    kind: DataKind
    path: Path
    identities: tuple[str, ...] = ()
    replace: bool = False


class DataTransferResult(ApplicationDTO):
    action: TransferAction
    kind: DataKind
    path: Path
    count: int
    skipped: int = 0
    replaced: int = 0
    restart_required: bool = False
    diagnostics: tuple[Diagnostic, ...] = ()


class DataTransferItem(ApplicationDTO):
    identity: str
    label: str


class DataTransferService:
    """Host-neutral entry point for typed configuration and data archives."""

    def __init__(self, home: Path, *, sessions: Callable[[], SessionTransferService]) -> None:
        self.home = home
        self.sessions = sessions

    def archive_kind(self, path: Path) -> DataKind:
        """Identify archive metadata; validate complete payloads only on import."""
        return read_archive_index(path.expanduser()).kind

    def selection_items(self, request: DataTransferRequest) -> tuple[DataTransferItem, ...]:
        """List selectable source records without publishing data or resolving dependencies."""
        if request.kind == "sessions":
            if request.action == "import":
                index = read_archive_index(request.path.expanduser())
                if index.kind != "sessions":
                    raise DataTransferError("archive does not contain Sessions")
                if isinstance(index, ArchiveManifest):
                    from ouro.application.transfer.sessions import session_archive_index

                    index = session_archive_index(index)
                return tuple(
                    DataTransferItem(identity=item.identity, label=item.label)
                    for item in index.items
                )
            records = self.sessions().sessions.read_catalog().sessions
            return tuple(
                DataTransferItem(
                    identity=record.session_id, label=record.title or "Untitled session"
                )
                for record in records
                if record.session_kind == "primary"
            )
        if request.kind == "skills" and request.action == "export":
            from ouro.skills.loader import SkillLoader

            return tuple(
                DataTransferItem(identity=skill.location, label=skill.name)
                for skill in SkillLoader(self.home / "skills").load_catalog().skills
            )
        return ()

    def transfer(self, request: DataTransferRequest) -> DataTransferResult:
        if request.identities and not (
            request.kind == "sessions" or (request.action == "export" and request.kind == "skills")
        ):
            raise DataTransferError("--id selects Sessions for either action or skills for export")
        path = request.path.expanduser().absolute()
        if request.action == "export":
            self._validate_export_destination(path)
        diagnostics: tuple[Diagnostic, ...] = ()
        skipped = replaced = 0
        try:
            if request.action == "export":
                if request.kind == "sessions":
                    archive = self.sessions().export(request.identities)
                    count = len(archive.manifest.data["bundle"]["sessions"])
                elif request.kind == "skills":
                    from ouro.transfer.skills import export_skills

                    archive = export_skills(self.home, request.identities)
                    count = len(archive.manifest.data["names"])
                else:
                    from ouro.application.transfer.configuration import export_configuration

                    archive = export_configuration(self.home, request.kind)
                    count = 1
                write_archive(path, archive, replace=request.replace)
            else:
                archive = read_archive(path, request.kind)
                if request.kind == "sessions":
                    imported = self.sessions().import_data(
                        archive, request.identities, replace=request.replace
                    )
                    count, diagnostics = imported.count, imported.diagnostics
                    skipped, replaced = imported.skipped, imported.replaced
                elif request.kind == "skills":
                    from ouro.transfer.skills import import_skills

                    count = import_skills(self.home, archive, replace=request.replace)
                else:
                    from ouro.application.transfer.configuration import import_configuration

                    count = import_configuration(self.home, archive, replace=request.replace)
        except OSError as exc:
            raise DataTransferError(f"could not {request.action} {request.kind} data") from exc
        return DataTransferResult(
            action=request.action,
            kind=request.kind,
            path=path,
            count=count,
            skipped=skipped,
            replaced=replaced,
            restart_required=request.action == "import"
            and request.kind not in {"prompts", "skills"}
            and (request.kind != "sessions" or replaced > 0),
            diagnostics=diagnostics,
        )

    def _validate_export_destination(self, path: Path) -> None:
        destination = path.resolve()
        root = self.home.resolve()
        if any(
            destination.is_relative_to(root / directory)
            for directory in ("config", "sessions", "resources", "skills", "credentials", "locks")
        ) or destination in {root / "sessions.sqlite3", root / "layout.json"}:
            raise DataTransferError("export destination must be outside OURO's managed data paths")


__all__ = [
    "DATA_KINDS",
    "DataKind",
    "DataTransferError",
    "DataTransferItem",
    "DataTransferRequest",
    "DataTransferResult",
    "DataTransferService",
    "TransferAction",
]

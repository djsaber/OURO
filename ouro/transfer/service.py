from __future__ import annotations

from pathlib import Path
from shutil import copyfileobj
from typing import TYPE_CHECKING, Literal

from ouro.kernel.errors import ConflictError, InvalidBundleError, MissingRecordError
from ouro.serialization import ApplicationDTO, Diagnostic
from ouro.transfer.archive import (
    DATA_KINDS,
    ArchiveManifest,
    DataKind,
    DataTransferError,
    archive_output,
    read_archive,
    read_archive_index,
    write_archive,
)

if TYPE_CHECKING:
    from ouro.adapters.sqlite.archive import SessionImport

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


def _session_notices(imported: SessionImport) -> tuple[Diagnostic, ...]:
    notices = []
    for meta in imported.sessions:
        refs = imported.references[meta.session_id]
        if refs.paths:
            notices.append(
                Diagnostic(
                    code="session_file_references_preserved",
                    severity="info",
                    component="data_transfer",
                    session_id=meta.session_id,
                    message="Referenced files resolve against the source workspace.",
                    metadata={"paths": sorted(refs.paths)},
                )
            )
        if refs.owners or refs.tools or meta.model_route:
            notices.append(
                Diagnostic(
                    code="session_external_references_preserved",
                    severity="info",
                    component="data_transfer",
                    session_id=meta.session_id,
                    message="Continuation requires the referenced capabilities.",
                    metadata={
                        "plugins": sorted(refs.owners),
                        "tools": sorted(refs.tools),
                        "model": meta.model_route,
                    },
                )
            )
    return tuple(notices)


class DataTransferService:
    """Host-neutral entry point for typed configuration and data archives."""

    def __init__(self, home: Path) -> None:
        self.home = home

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
                    return tuple(
                        DataTransferItem(
                            identity=row["session_id"], label=row["title"] or "Untitled session"
                        )
                        for row in index.data["records"]["sessions"]
                        if row["kind"] == "primary"
                    )
                return tuple(
                    DataTransferItem(identity=item.identity, label=item.label)
                    for item in index.items
                )
            from ouro.adapters.sqlite import SQLiteStore

            with SQLiteStore(self.home) as store:
                return tuple(
                    DataTransferItem(identity=sid, label=title or "Untitled session")
                    for sid, title in store.export_items()
                )
        if request.kind == "skills" and request.action == "export":
            from ouro.transfer.skills import skill_export_items

            return tuple(
                DataTransferItem(identity=str(path), label=label)
                for path, label in skill_export_items(self.home)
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
            if request.kind == "sessions":
                from ouro.adapters.sqlite import SQLiteStore

                with SQLiteStore(self.home) as store:
                    if request.action == "export":
                        bundle, count = store.export_sessions(request.identities)
                        with bundle, archive_output(path, replace=request.replace) as target:
                            with target.open("wb") as output:
                                copyfileobj(bundle, output)
                    else:
                        with path.open("rb") as source:
                            imported = store.import_sessions(
                                source, request.identities, replace=request.replace
                            )
                            count, skipped, replaced = imported.counts
                            diagnostics = _session_notices(imported)
            elif request.action == "export":
                if request.kind == "skills":
                    from ouro.transfer.skills import export_skills

                    archive = export_skills(self.home, request.identities)
                    count = len(archive.manifest.data["names"])
                else:
                    from ouro.transfer.configuration import export_configuration

                    archive = export_configuration(self.home, request.kind)
                    count = 1
                write_archive(path, archive, replace=request.replace)
            else:
                archive = read_archive(path, request.kind)
                if request.kind == "skills":
                    from ouro.transfer.skills import import_skills

                    count = import_skills(self.home, archive, replace=request.replace)
                else:
                    from ouro.transfer.configuration import import_configuration

                    count = import_configuration(self.home, archive, replace=request.replace)
        except MissingRecordError as exc:
            raise DataTransferError(f"Session not found: {exc.args[0]}") from exc
        except (InvalidBundleError, ConflictError) as exc:
            raise DataTransferError(str(exc)) from exc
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
            for directory in (
                "config",
                "resources",
                "skills",
                "credentials",
                "locks",
                "trash",
                "plugins",
            )
        ) or destination in {
            root / name
            for name in ("ouro.db", "ouro.db-wal", "ouro.db-shm", "ouro.db-journal", "engine.json")
        }:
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

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import cast
from weakref import ReferenceType, ref

from textual.worker import Worker

from ouro.kernel.errors import OuroError
from ouro.transfer.service import (
    DATA_KINDS,
    DataKind,
    DataTransferItem,
    DataTransferRequest,
    DataTransferResult,
    TransferAction,
)
from ouro.tui.runtime.config_gateway import ConfigGateway
from ouro.tui.terminal.theme import theme_for
from ouro.tui.ui.editors import Confirmation, MultiChoiceScreen
from ouro.tui.ui.form import FieldSpec, FormScreen
from ouro.tui.ui.menu import ChoiceScreen, loading_menu
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.context import Notify


class ArchivePathScreen(FormScreen[str]):
    """Browse archive files or choose an export folder using the shared menu."""

    def __init__(self, *, directory: Path, filename: str | None) -> None:
        self._directory = directory.expanduser().absolute()
        self._entries: tuple[Choice, ...] = ()
        values = {"location": str(self._directory)}
        if filename is not None:
            values["filename"] = filename
        super().__init__(
            title="SAVE ARCHIVE" if filename is not None else "OPEN ARCHIVE",
            placeholder="Filter folders and archives…",
            values=values,
            save=None,
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        yield FieldSpec("location", "Folder", "LOCATION")
        yield Choice("home", "Home folder", group="LOCATION")
        yield Choice(
            "parent",
            "Parent folder",
            group="LOCATION",
            disabled=self._directory.parent == self._directory,
        )
        if "filename" in self.values:
            yield FieldSpec("filename", "File name", "ARCHIVE")
            yield Choice("save", "Use this location", group="ARCHIVE")
        yield from self._entries

    async def prepare(self) -> None:
        self._choices = await self._path_choices()

    @staticmethod
    def _listing(directory: Path, opening: bool) -> tuple[Choice, ...]:
        archives: list[Choice] = []
        folders: list[Choice] = []
        for path in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
            if path.info.is_dir():
                folders.append(Choice(f"directory:{path.name}", path.name, group="FOLDERS"))
            elif opening and path.suffix.lower() == ".zip" and path.info.is_file():
                archives.append(Choice(f"file:{path.name}", path.name, group="ARCHIVES"))
        return (*archives, *folders)

    async def _path_choices(self) -> tuple[Choice, ...]:
        self.values["location"] = str(self._directory)
        try:
            with loading_menu(self.app):
                self._entries = await asyncio.to_thread(
                    self._listing, self._directory, "filename" not in self.values
                )
        except OSError as exc:
            self.notify(str(exc), severity="error", markup=False)
            self._entries = ()
        return self.rows()

    async def _save_field(self, field_id: str, value: str) -> tuple[Choice, ...] | None:
        try:
            if field_id == "location":
                if not value.strip():
                    raise ValueError("Choose an existing folder")
                path = Path(value).expanduser()
                if not path.is_absolute():
                    path = self._directory / path
                if not await asyncio.to_thread(path.is_dir):
                    raise ValueError("Choose an existing folder")
                self._directory = path.absolute()
            elif field_id == "filename":
                if not value.strip() or Path(value).name != value or value in {".", ".."}:
                    raise ValueError("Enter a file name without a folder")
                self.values["filename"] = (
                    value if value.lower().endswith(".zip") else f"{value}.zip"
                )
        except (OSError, RuntimeError, ValueError) as exc:
            self.notify(str(exc), severity="error", markup=False)
            return None
        return await self._path_choices()

    async def activate(self, value: str) -> None:
        if value == "save":
            self.dismiss(str(self._directory / self.values["filename"]))
            return
        if value.startswith("file:"):
            self.dismiss(str(self._directory / value.removeprefix("file:")))
            return
        if value == "home":
            self._directory = Path.home()
        elif value == "parent":
            self._directory = self._directory.parent
        elif value.startswith("directory:"):
            self._directory /= value.removeprefix("directory:")
        await self._path_choices()


TRANSFER_KIND_LABELS = {
    "providers": "Provider configuration",
    "provider-templates": "Provider templates",
    "mcp": "MCP configuration",
    "agents": "Agent configuration",
    "prompts": "Personal prompt configuration",
    "sessions": "Sessions and attachments",
    "skills": "Native skill files",
}


def _transfer_summary(result: DataTransferResult) -> str:
    exporting = result.action == "export"
    action = "exported to" if exporting else "imported from"
    if result.kind in {"sessions", "skills"}:
        unit = result.kind[:-1] if result.count == 1 else result.kind
        what = f"{result.count} {unit}"
    else:
        what = TRANSFER_KIND_LABELS[result.kind]
    lines = [f"{what} {action} {result.path}"]
    if result.skipped or result.replaced:
        lines.append(f"Sessions skipped: {result.skipped}. Sessions replaced: {result.replaced}.")
    if result.restart_required:
        lines.append("Restart OURO to use the imported data.")
    if result.diagnostics:
        lines.append(
            f"Sessions with external references: {len(result.diagnostics)}. "
            "You can read their history now. Continuing may require the original plugins, "
            "tools, models or files."
        )
    return "\n".join(lines)


@dataclass
class DataTransferProgress:
    request: DataTransferRequest | None = None
    running: bool = False
    result: DataTransferResult | None = None
    error: str | None = None


class DataTransferScreen(FormScreen[str]):
    """Choose transfer settings without composing flags or typing record identities."""

    def __init__(
        self,
        *,
        action: TransferAction,
        kind: DataKind | None,
        directory: Path,
        load_items: Callable[[DataTransferRequest], Awaitable[tuple[DataTransferItem, ...]]],
        identify_archive: Callable[[Path], Awaitable[DataKind]],
        progress: DataTransferProgress,
        on_submit: Callable[[DataTransferRequest], None],
        current_session_id: str | None = None,
    ) -> None:
        self._current_session_id = current_session_id
        self._action = action
        self._kind = kind
        self._directory = directory
        self._path = self._default_path() if action == "export" else None
        self._identities: tuple[str, ...] = (current_session_id,) if current_session_id else ()
        self._load_items = load_items
        self._identify_archive = identify_archive
        self._identifying = False
        self._loading_items = False
        self._archive_error: str | None = None
        self._progress = progress
        self._on_submit = on_submit
        super().__init__(
            title="EXPORT CURRENT SESSION" if current_session_id else f"{action.upper()} DATA",
            save=None,
            toggles={"replace": False},
            interaction_hint=ChoiceScreen.DEFAULT_HINT,
        )
        self._on_refresh = self._current_choices

    async def _current_choices(self) -> tuple[Choice, ...]:
        return self.rows()

    def _default_path(self) -> Path:
        return self._directory / f"ouro-{self._kind}-{datetime.now():%Y%m%d-%H%M%S}.zip"

    def _request(self) -> DataTransferRequest:
        if self._kind is None:
            raise ValueError("Choose a valid OURO archive first")
        return DataTransferRequest(
            action=self._action,
            kind=self._kind,
            path=self._path or self._directory,
            identities=self._identities,
            replace=self.toggles["replace"],
        )

    async def activate(self, selected: str) -> None:
        try:
            if selected == "path":
                value = await self.open_child(
                    ArchivePathScreen(
                        directory=self._path.parent if self._path else self._directory,
                        filename=self._path.name
                        if self._action == "export" and self._path
                        else None,
                    )
                )
                if value is not None and (self._action == "import" or Path(value) != self._path):
                    self._path = Path(value)
                    if self._action == "import":
                        self._kind = None
                        self._identities = ()
                        self.toggles["replace"] = False
                        self._archive_error = None
                        self._identifying = True
                        _worker: Worker[None] = self.run_worker(
                            partial(self._inspect_archive, self._path),
                            group="archive-inspection",
                            exclusive=True,
                        )
            elif selected == "selection" and self._current_session_id is None:
                await self._choose_selection()
            elif selected == "submit" and self._path is not None and self._kind is not None:
                self._on_submit(self._request())
        except (OuroError, OSError, ValueError) as exc:
            self.notify(str(exc), severity="error", markup=False)

    async def _inspect_archive(self, path: Path) -> None:
        try:
            self._kind = await self._identify_archive(path)
        except (OuroError, OSError, ValueError) as exc:
            self._archive_error = str(exc)
        self._identifying = False
        await self.refresh_choices()

    async def _choose_selection(self) -> None:
        value = await self.pick(
            "TRANSFER SCOPE",
            (Choice("all", "All"), Choice("selected", "Choose specific items")),
            initial_value="selected" if self._identities else "all",
        )
        if value == "all":
            self._identities = ()
        elif value == "selected":
            self._loading_items = True
            _worker: Worker[None] = self.run_worker(
                partial(self._open_selection, self._request()),
                group="transfer-selection",
                exclusive=True,
            )

    async def _open_selection(self, request: DataTransferRequest) -> None:
        try:
            items = await self._load_items(request)
            if self._kind != request.kind or self._path != request.path:
                return
            if not items:
                self.notify(
                    f"No {request.kind} available to {request.action}.",
                    severity="information",
                    markup=False,
                )
                return

            async def confirm(identities: tuple[str, ...]) -> None:
                if not identities:
                    self.notify("Select at least one item, or choose All", severity="warning")
                    return
                self._identities = identities
                screen.dismiss("selected")

            screen = MultiChoiceScreen(
                title="SELECT SESSIONS" if self._kind == "sessions" else "SELECT SKILLS",
                placeholder="Search by title or name…",
                choices=tuple(
                    Choice(item.identity, item.label, trailing=item.identity) for item in items
                ),
                on_confirm=confirm,
                confirmation=Confirmation("Use"),
                selected_values=self._identities,
            )
            await self.open_child(screen)
        except (OuroError, OSError, ValueError) as exc:
            self.notify(str(exc), severity="error", markup=False)
        finally:
            self._loading_items = False
            await self.refresh_choices()

    def fields(self) -> Iterable[FieldSpec | Choice]:

        importing = self._action == "import"
        if self._kind is not None:
            label = (
                "Current session"
                if self._current_session_id
                else "Detected data"
                if importing
                else "Data"
            )
            yield Choice(
                "kind",
                label,
                trailing=self._current_session_id or TRANSFER_KIND_LABELS[self._kind],
                disabled=True,
                group="TRANSFER",
            )
        yield Choice(
            "path",
            "Archive file" if importing else "Save archive to",
            trailing=str(self._path) if self._path else "Choose file",
            group="TRANSFER",
        )
        if self._identifying or self._archive_error:
            yield Choice(
                "archive-status",
                "Reading archive" if self._identifying else "Cannot read archive",
                description=self._archive_error or "",
                loading=self._identifying,
                disabled=True,
                group="STATUS",
            )
        if not self._current_session_id and (
            self._kind == "sessions" or not importing and self._kind == "skills"
        ):
            yield Choice(
                "selection",
                "Sessions" if self._kind == "sessions" else "Skills",
                trailing=f"{len(self._identities)} selected" if self._identities else "All",
                description="Loading selection…" if self._loading_items else "",
                loading=self._loading_items,
                disabled=self._loading_items or (importing and self._path is None),
                group="TRANSFER",
            )
        if importing and self._kind == "sessions":
            yield Choice(
                "replace",
                "Existing sessions",
                group="TRANSFER",
                trailing_badge="Skip",
                disabled=True,
                description="To replace trees, stop the engine and use ouro data import --replace.",
            )
        elif self._kind:
            yield FieldSpec(
                "replace", "Replace existing data", "TRANSFER", "toggle", badges=("No", "Yes")
            )
        yield Choice(
            "submit",
            self._action.title(),
            disabled=self._path is None or self._kind is None or self._progress.running,
            group="ACTION",
        )
        yield from self._progress_choices()

    def _progress_choices(self) -> tuple[Choice, ...]:
        progress = self._progress
        request = progress.request
        if request is None:
            return ()
        action = request.action.title()
        if progress.running:
            return (
                Choice(
                    "progress",
                    f"{action} in progress",
                    description=f"{TRANSFER_KIND_LABELS[request.kind]} · {request.path}",
                    loading=True,
                    disabled=True,
                    group="STATUS",
                ),
            )
        if progress.error is not None:
            return (
                Choice(
                    "progress",
                    f"{action} failed",
                    description=progress.error,
                    description_accent=theme_for(self).danger,
                    disabled=True,
                    group="STATUS",
                ),
            )
        if progress.result is not None:
            return tuple(
                Choice(f"result:{index}", line, disabled=True, group="RESULT")
                for index, line in enumerate(_transfer_summary(progress.result).splitlines())
            )
        return ()


class TransferWorkflows:
    """Own transfer progress while the App owns execution and screen navigation."""

    def __init__(
        self,
        *,
        config: ConfigGateway,
        workspace: Callable[[], str | None],
        show: Callable[[ChoiceScreen], object],
        notify: Notify,
        start: Callable[[Callable[[], Coroutine[None, None, None]]], object],
    ) -> None:
        self._config = config
        self._workspace = workspace
        self._show = show
        self._notify = notify
        self._start = start
        self.progress: DataTransferProgress | None = None
        self._screen_ref: ReferenceType[DataTransferScreen] | None = None

    def export_session(self, session_id: str | None) -> None:
        if session_id is None:
            self._notify("Open the conversation you want to export.", severity="warning")
            return
        self.open("export", "sessions", current_session_id=session_id)

    def choose(self, *, menu: ChoiceScreen) -> None:
        async def select_kind(kind: str) -> None:
            self.open("export", cast(DataKind, kind), menu=menu)

        async def select_action(selected: str) -> None:
            action = cast(TransferAction, selected)
            if action == "import":
                self.open("import", None, menu=menu)
                return

            menu.push_page(
                title=f"{action.upper()} DATA",
                placeholder=None,
                choices=tuple(Choice(kind, TRANSFER_KIND_LABELS[kind]) for kind in DATA_KINDS),
                on_select=select_kind,
            )

        choices = (Choice("import", "Import data"), Choice("export", "Export data"))
        menu.push_page(title="DATA", placeholder=None, choices=choices, on_select=select_action)

    def open(
        self,
        action: TransferAction,
        kind: DataKind | None,
        *,
        menu: ChoiceScreen | None = None,
        current_session_id: str | None = None,
    ) -> None:
        if self.progress is None:
            self.progress = DataTransferProgress()
        screen = DataTransferScreen(
            action=action,
            kind=kind,
            directory=Path(self._workspace() or Path.cwd()),
            load_items=self._config.data_transfer_items,
            identify_archive=self._config.data_archive_kind,
            progress=self.progress,
            on_submit=self.submit,
            current_session_id=current_session_id,
        )
        self._screen_ref = ref(screen)
        if menu is not None:
            menu.show_child(screen)
        else:
            self._show(screen)

    def submit(self, request: DataTransferRequest) -> None:
        progress = self.progress
        assert progress is not None
        if progress.running:
            return
        progress.request = request
        progress.running = True
        progress.result = None
        progress.error = None
        self._start(partial(self._run, request))

    async def _run(self, request: DataTransferRequest) -> None:
        progress = self.progress
        assert progress is not None
        try:
            progress.result = await self._config.transfer_data(request)
        except Exception as exc:  # noqa: BLE001 - surface operation errors inside the menu.
            progress.error = str(exc)
        finally:
            progress.running = False
        if progress.error is not None:
            self._notify(
                progress.error,
                title=f"{request.action.title()} failed",
                severity="error",
                timeout=10,
                markup=False,
            )
        elif progress.result is not None:
            self._notify(
                _transfer_summary(progress.result),
                title=f"{request.action.title()} completed",
                timeout=6,
                markup=False,
            )
        screen = self._screen_ref() if self._screen_ref else None
        if screen is not None:
            await screen.refresh_choices()

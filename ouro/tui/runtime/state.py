"""Coordinate asynchronous work owned by a single window."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ouro.kernel.session import DEFAULT_SESSION_TITLE

SessionCapability = Literal[
    "browse", "submit", "respond", "configure", "manage", "control", "branch"
]

if TYPE_CHECKING:
    from ouro.config.models import AvailableModel, ModelReasoningState
    from ouro.kernel.reasoning import ReasoningRequest
    from ouro.kernel.session import ApprovalMode
    from ouro.tui.runtime.models import (
        AgentTreeNode,
        PendingInteraction,
        QueuedInput,
        SessionCatalogEntry,
        SessionHistoryAnchor,
        TuiSystemStatus,
    )
    from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
    from ouro.tui.runtime.stream import SessionProjection, WindowObservation, WindowTree


class LatestRunner[T]:
    """Read the latest request once per burst and commit only a current result."""

    def __init__(
        self, load: Callable[[], Awaitable[T]], apply: Callable[[T], None] | None = None
    ) -> None:
        self._load = load
        self._apply = apply
        self._task: asyncio.Task[None] | None = None
        self._revision = 0
        self._pending = False
        self._closed = False

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and not self._task.cancelling()

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.shield(self._task)

    def request(self) -> asyncio.Task[None] | None:
        """Return the shared task for this burst, or ignore requests after close."""
        if self._closed:
            return None
        self._revision += 1
        self._pending = True
        if not self.running:
            self._task = asyncio.create_task(
                self._run(self._task if self._task and not self._task.done() else None)
            )
        return self._task

    async def _run(self, retiring: asyncio.Task[None] | None) -> None:
        if retiring is not None:
            await asyncio.gather(retiring, return_exceptions=True)
        while self._pending:
            self._pending = False
            revision = self._revision
            try:
                result = await self._load()
            except Exception:
                if revision == self._revision:
                    raise
                continue
            if self._apply is not None and revision == self._revision:
                self._apply(result)

    def cancel(self) -> None:
        """Abandon the current intent without closing the runner."""
        self._revision += 1
        self._pending = False
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def close(self) -> None:
        """Invalidate outstanding results and wait for active work to release resources."""
        self._closed = True
        self.cancel()
        if self._task is not None and not self._task.done():
            await asyncio.gather(self._task, return_exceptions=True)


@dataclass(slots=True)
class SessionState:
    """One window's control session, visible projection and navigation generation."""

    approval_mode: ApprovalMode
    unattended: bool
    reasoning: ReasoningRequest
    changed: Callable[[], None]
    session_id: str | None = None
    revision: int = 0
    load_generation: int = 0
    workspace: str | None = None
    model_route: str | None = None
    archived: bool = False
    creating: bool = False

    title: str = DEFAULT_SESSION_TITLE
    projection: SessionProjection | None = None
    agent: AgentTreeNode | None = None
    observation: WindowObservation | None = None
    tree: WindowTree | None = None
    side_sessions: tuple[SessionCatalogEntry, ...] = ()
    nodes: dict[str, AgentTreeNode] = field(default_factory=dict)
    root_status: str = "idle"
    forking_revision: int | None = None
    continuing: set[str] = field(default_factory=set)
    switching_to: str | None = None
    surface_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def root_id(self) -> str | None:
        return self.tree.root_session_id if self.tree else None

    @property
    def visible_id(self) -> str | None:
        return self.projection.session_id if self.projection else None

    def allows(self, operation: SessionCapability) -> bool:
        if operation == "browse":
            return True
        if self.agent is not None:
            return False
        if operation == "respond":
            return self.projection is not None or self.session_id is not None
        if operation in ("control", "branch"):
            return self.session_id is not None
        return True

    @property
    def scroll_by_run(self) -> bool:
        return self.agent is not None

    def options(self) -> dict[str, Any]:
        return dict(
            workspace=self.workspace,
            model_route=self.model_route,
            approval_mode=self.approval_mode,
            unattended=self.unattended,
            reasoning=asdict(self.reasoning),
        )

    def require_session(self) -> str:
        if self.session_id is None:
            raise RuntimeError("no active session")
        return self.session_id

    def clear(self) -> None:
        self.revision += 1
        self.load_generation += 1
        self.creating = False
        self.session_id = None
        self.archived = False

    async def set_workspace(self, value: str) -> str:
        if self.session_id is not None or self.creating:
            raise ValueError("Start a new conversation to choose a different workspace.")
        revision = self.revision
        normalized = value.strip()
        if not normalized:
            raise ValueError("Workspace path must not be empty")

        def resolve() -> str:
            candidate = Path(normalized).expanduser()
            try:
                workspace = candidate.resolve(strict=True)
            except OSError as exc:
                raise ValueError(f"Workspace does not exist: {candidate}") from exc
            if not workspace.is_dir():
                raise ValueError(f"Workspace is not a directory: {workspace}")
            return str(workspace)

        workspace = await asyncio.to_thread(resolve)
        if revision != self.revision or self.session_id is not None or self.creating:
            raise ValueError("The conversation changed before the workspace was selected.")
        if self.workspace != workspace:
            self.revision += 1
            self.workspace = workspace
        self.changed()
        return workspace


@dataclass(slots=True)
class HistoryLoadRequest:
    revision: int
    all_pages: bool = False
    navigate_to: str | None = None


@dataclass(slots=True)
class HistoryState[Cache]:
    show_harness_messages: bool
    sessions: OrderedDict[str, Cache] = field(default_factory=OrderedDict)
    anchor: SessionHistoryAnchor | None = None
    next_before_seq: int | None = None
    run_ids: set[str] = field(default_factory=set)
    request: HistoryLoadRequest | None = None
    load_failed: bool = False


@dataclass(slots=True)
class InteractionState:
    pending: PendingInteraction | None = None
    agents: tuple[PendingInteraction, ...] = ()
    reply: Literal["freeform", "feedback"] | None = None
    panel: Literal["question", "review", "approval"] | None = None
    editing: str | None = None
    interrupted_commands: dict[str, str] = field(default_factory=dict)
    submission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    queued_inputs: tuple[QueuedInput, ...] = ()
    waiting: bool = False
    queue_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class StatusState:
    system: TuiSystemStatus
    models: tuple[AvailableModel, ...] = ()
    reasoning: ModelReasoningState | None = None
    task_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class DisplayState:
    store: TuiPreferencesStore
    preferences: TuiPreferences
    saturation: int
    save_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_theme: str | None = None
    pending_saturation: int | None = None

    async def update_preferences(
        self,
        *,
        recent_action: str | None = None,
        recent_workspace: str | None = None,
        current: Callable[[], bool] | None = None,
        skip_unchanged: bool = True,
        **changes: object,
    ) -> bool:
        """Derive changes from the latest saved preferences under the window lock."""
        from ouro.kernel.errors import OuroError
        from ouro.tui.runtime.preferences import MAX_RECENT_WORKSPACES

        async with self.save_lock:
            if current is not None and not current():
                return False
            if recent_action is not None:
                actions = self.preferences.recent_actions
                changes["recent_actions"] = (
                    recent_action,
                    *(a for a in actions if a != recent_action),
                )[:3]
            if recent_workspace is not None:
                paths = self.preferences.recent_workspaces
                changes["recent_workspaces"] = (
                    recent_workspace,
                    *(p for p in paths if p != recent_workspace),
                )[:MAX_RECENT_WORKSPACES]
            updated = self.preferences.model_copy(update=changes)
            if skip_unchanged and updated == self.preferences:
                return False
            try:
                await asyncio.to_thread(self.store.save, updated)
            except OuroError:
                if recent_action is not None:
                    self.preferences = updated
                raise
            if current is not None and not current():
                return False
            self.preferences = updated
            return True


@dataclass(slots=True)
class WindowState[Cache]:
    """Own independent session, history and presentation state for one window."""

    session: SessionState
    history: HistoryState[Cache]
    status: StatusState
    display: DisplayState
    interaction: InteractionState = field(default_factory=InteractionState)
    starting: bool = True
    closing: bool = False

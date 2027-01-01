from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal, TypedDict

from .errors import ConflictError
from .message import MessageRecord
from .values import JsonObject, new_id, now

INPUT_REFERENCE_LIMIT = 16
DEFAULT_MODEL = "default"
DEFAULT_SESSION_TITLE = "New conversation"


type SessionKind = Literal["primary", "subagent"]
type SessionStatus = Literal["idle", "running", "suspended", "failed"]
type ApprovalMode = Literal["ask", "review", "full_auto"]
type SessionInputMode = Literal["follow_up", "steer"]


@dataclass(frozen=True, slots=True)
class SessionMeta:
    session_id: str = field(default_factory=lambda: new_id("ses"))
    kind: SessionKind = "primary"
    root_session_id: str = ""
    parent_session_id: str | None = None
    delegation_id: str | None = None
    workspace: str | None = None
    model_route: str | None = None
    reasoning: JsonObject = field(default_factory=dict)
    approval_mode: ApprovalMode = "ask"
    unattended: bool = False
    created_at: datetime = field(default_factory=now)
    namespace: str = "default"

    def __post_init__(self) -> None:
        if self.workspace is not None and (
            not isinstance(self.workspace, str) or not self.workspace.strip()
        ):
            raise ValueError("workspace must be a nonblank path or None")
        if self.approval_mode not in {"ask", "review", "full_auto"}:
            raise ValueError(f"invalid approval_mode: {self.approval_mode!r}")
        if type(self.unattended) is not bool:
            raise ValueError("unattended must be a boolean")
        if self.kind == "primary":
            if (
                self.parent_session_id
                or self.delegation_id
                or self.root_session_id not in ("", self.session_id)
            ):
                raise ValueError("primary session must be its own root")
            object.__setattr__(self, "root_session_id", self.session_id)
        elif not (self.parent_session_id and self.delegation_id and self.root_session_id):
            raise ValueError("child session requires root, parent and delegation")


class SessionMetaPatch(TypedDict, total=False):
    workspace: str | None
    model_route: str | None
    reasoning: JsonObject
    approval_mode: ApprovalMode
    unattended: bool


def normalize_session_title(value: str) -> str:
    title = " ".join(value.split())
    if not 1 <= len(title) <= 160:
        raise ValueError("session title must contain 1 to 160 characters")
    return title


def input_title(messages: tuple[MessageRecord, ...]) -> str | None:
    for message in messages:
        if message.role != "user" or message.meta.session_input_source in {"host", "plugin"}:
            continue
        if title := " ".join(message.text.split())[:60].rstrip():
            return title
        if isinstance(message.content, list):
            for block in message.content:
                name = block.get("name")
                if block.get("type") == "skill_activation" and isinstance(name, str) and name:
                    return " ".join(f"Skill: {name}".split())[:60].rstrip()
    return None


@dataclass(frozen=True, slots=True, init=False)
class SessionUiMeta:
    title: str
    title_source: str
    pinned: bool
    archived: bool
    tags: tuple[str, ...]

    def __init__(
        self,
        title: str | None = None,
        title_source: str = "fallback",
        pinned: bool = False,
        archived: bool = False,
        tags: tuple[str, ...] = (),
    ) -> None:
        object.__setattr__(
            self,
            "title",
            DEFAULT_SESSION_TITLE if title is None else normalize_session_title(title),
        )
        object.__setattr__(self, "title_source", "placeholder" if title is None else title_source)
        object.__setattr__(self, "pinned", pinned)
        object.__setattr__(self, "archived", archived)
        object.__setattr__(self, "tags", tags)


class SessionUiMetaPatch(TypedDict, total=False):
    title: str
    title_source: str
    pinned: bool
    archived: bool
    tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SessionState:
    status: SessionStatus
    active_run_id: str | None
    history_epoch: int
    last_message_id: str | None
    active_compaction_id: str | None
    updated_at: datetime
    media_elided_through_seq: int = 0
    queue_paused: bool = False


@dataclass(frozen=True, slots=True)
class ActiveMode:
    mode_id: str
    owner_id: str
    activation_id: str
    exclusive_domain: str | None = None
    state: JsonObject = field(default_factory=dict)
    revision: int = 0
    branch_policy: Literal["copy", "reset", "reject"] = "reset"
    projection_tags: tuple[str, ...] = ()
    usage_binding: str | None = None
    context_delivered: bool = False

    def __post_init__(self) -> None:
        if not all(
            isinstance(v, str) and v for v in (self.mode_id, self.owner_id, self.activation_id)
        ):
            raise ValueError("invalid mode identity")
        if self.exclusive_domain is not None and not isinstance(self.exclusive_domain, str):
            raise ValueError("invalid mode domain")
        if type(self.context_delivered) is not bool:
            raise ValueError("invalid mode delivery state")
        if self.usage_binding is not None and (
            not isinstance(self.usage_binding, str) or not self.usage_binding.strip()
        ):
            raise ValueError("invalid usage binding")
        if not isinstance(self.state, dict) or type(self.revision) is not int or self.revision < 0:
            raise ValueError("invalid mode state or revision")
        if self.branch_policy not in ("copy", "reset", "reject"):
            raise ValueError("invalid mode branch policy")
        if not isinstance(self.projection_tags, (tuple, list)) or not all(
            isinstance(tag, str) for tag in self.projection_tags
        ):
            raise ValueError("invalid mode projection tags")
        object.__setattr__(self, "projection_tags", tuple(self.projection_tags))

    @property
    def version(self) -> tuple[str, int]:
        return self.activation_id, self.revision


@dataclass(frozen=True, slots=True)
class ModeMutation:
    mode_id: str
    expected: tuple[str, int] | None
    replacement: ActiveMode | None
    after_message_id: str | None = None
    release_activation: str | None = None


@dataclass(frozen=True, slots=True)
class SessionModeState:
    modes: tuple[ActiveMode, ...] = ()

    def __post_init__(self) -> None:
        if len(self.modes) < 2:
            return
        if len({m.mode_id for m in self.modes}) != len(self.modes):
            raise ConflictError("duplicate active mode ID")
        domains: dict[str, str] = {}
        for mode in self.modes:
            if (domain := mode.exclusive_domain) is not None:
                if domain in domains:
                    raise ConflictError(
                        f"exclusive mode conflict: {domains[domain]} and {mode.mode_id} "
                        "cannot be active together"
                    )
                domains[domain] = mode.mode_id

    def apply(self, mutations: tuple[ModeMutation, ...]) -> SessionModeState:
        active = {mode.mode_id: mode for mode in self.modes}
        for change in mutations:
            current = active.get(change.mode_id)
            if (current.version if current else None) != change.expected:
                raise ConflictError(f"stale mode: {change.mode_id}")
            new = change.replacement
            if new is None:
                if current is None:
                    raise ConflictError("cannot release an inactive mode")
                del active[change.mode_id]
            else:
                if new.mode_id != change.mode_id:
                    raise ValueError("invalid mode identity")
                if current and (
                    new.owner_id != current.owner_id
                    or (
                        new.activation_id != current.activation_id
                        and change.release_activation != current.activation_id
                    )
                ):
                    raise ConflictError("mode update requires its active owner")
                active[new.mode_id] = replace(new, revision=current.revision + 1 if current else 0)
        return SessionModeState(tuple(active[k] for k in sorted(active)))


@dataclass(frozen=True, slots=True)
class SessionLineage:
    source_id: str
    kind: Literal["branch", "side"]
    fork_message_id: str | None
    fork_run_id: str | None
    source_epoch: int
    source_seq: int

    @property
    def side_owner(self) -> str | None:
        return self.source_id if self.kind == "side" else None


@dataclass(frozen=True, slots=True)
class SessionFork:
    source_id: str
    point: str | None
    kind: Literal["branch", "side"] = "branch"
    before_input: bool = False


@dataclass(frozen=True, slots=True)
class SessionToolGrant:
    """Local consent for one registered tool in its reviewed workspace."""

    binding: JsonObject
    workspace: str | None
    base_dir: str

    @property
    def identity(self) -> str:
        return str(self.binding["identity"])


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    meta: SessionMeta
    ui: SessionUiMeta
    state: SessionState
    modes: SessionModeState
    lineage: SessionLineage | None = None
    tool_grants: tuple[SessionToolGrant, ...] = ()

    @property
    def side_owner(self) -> str | None:
        return self.lineage.side_owner if self.lineage else None

    @property
    def can_delegate(self) -> bool:
        return self.meta.kind == "primary" and self.side_owner is None

    def require_delegation_parent(self) -> None:
        if not self.can_delegate:
            raise ConflictError("only primary sessions outside side conversations can delegate")


type SessionDetail = SessionSnapshot


@dataclass(frozen=True, slots=True)
class SessionListQuery:
    archived: bool | None = False
    root_session_id: str | None = None
    limit: int = 100
    offset: int = 0
    session_id: str | None = None
    tree_of: str | None = None
    from_catalog: bool = False
    ready_only: bool = False
    side_of: str | None = None
    related_to: str | None = None
    namespace: str | None = None
    pinned: bool | None = None
    workspace: str | None = None
    model: str | None = None
    tags: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    text: str | None = None
    sort: Literal["pinned", "updated_desc", "created_desc", "title"] = "pinned"
    mode_owners: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SessionTreeQuery:
    session_id: str
    from_catalog: bool = False


@dataclass(frozen=True, slots=True)
class SessionTreeMember:
    session_id: str
    active_run_id: str | None
    root_session_id: str
    side_owner: str | None


@dataclass(frozen=True, slots=True)
class SessionSummary:
    session_id: str
    title: str
    pinned: bool
    status: SessionStatus
    last_activity_at: datetime
    meta: SessionMeta
    ui: SessionUiMeta
    updated_at: datetime
    catalog_status: str
    active_run_id: str | None
    recent_run_id: str | None
    last_message_preview: str
    message_count: int
    run_count: int
    resource_count: int
    lineage: SessionLineage | None = None


@dataclass(frozen=True, slots=True)
class SessionCatalogIssue:
    """The session identity and readable display fields of a damaged catalog entry."""

    session_id: str
    title: str
    catalog_error: str
    session_kind: SessionKind | None
    root_session_id: str | None
    namespace: str | None
    archived: bool


type CatalogEntry = SessionSummary | SessionCatalogIssue


@dataclass(frozen=True, slots=True)
class HistoryEdit:
    message_id: str
    history_epoch: int
    message_count: int


@dataclass(frozen=True, slots=True)
class QueuedInput:
    payload: JsonObject
    input_id: str = field(default_factory=new_id)
    source: Literal["user", "host", "plugin", "delegation", "task"] = "user"
    mode: SessionInputMode = "follow_up"
    owner_activation_id: str | None = None
    history_epoch: int | None = None
    created_at: datetime = field(default_factory=now)


def select_input_batch(
    entries: list[QueuedInput], *, all_at_once: bool, default_driver: str
) -> list[QueuedInput]:
    """Select the oldest complete input units that can share one run decision."""
    if not entries:
        return []
    first = entries[0]
    group = first.payload.get("session_input_batch_id")
    driver = first.payload.get("driver_id", default_driver)
    selected = [first]
    for entry in entries[1:]:
        if first.source in {"task", "delegation"} or entry.source in {"task", "delegation"}:
            break
        if entry.payload.get("model_route") != first.payload.get("model_route"):
            break
        if entry.payload.get("driver_id", default_driver) != driver:
            break
        if not all_at_once and (not group or entry.payload.get("session_input_batch_id") != group):
            break
        selected.append(entry)
    return selected


@dataclass(frozen=True, slots=True)
class InputDisposition:
    owner_id: str
    status: Literal["held", "pending", "cancelled"]
    command: str | None = None


@dataclass(frozen=True, slots=True)
class InputReceipt:
    input_id: str
    status: Literal["pending", "held", "consumed", "cancelled"]
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class TruncationResult:
    first_removed_id: str
    last_retained_id: str | None
    removed_count: int
    history_epoch: int
    modes: SessionModeState


@dataclass(frozen=True, slots=True)
class TrashedTree:
    trash_id: str
    session_id: str
    session_ids: tuple[str, ...]

import re
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from typing import Literal, NotRequired, TypedDict

from .permissions import AuthorizationRequirement
from .run import RunBudget
from .session import ApprovalMode
from .tool import ToolDefinition
from .values import JsonObject, new_id

ExecutionMode = Literal["sync", "async"]
ToolSelectionMode = Literal["all", "selected"]


SPAWN_AGENT = "SpawnAgent"
SEND_AGENT_MESSAGE = "SendAgentMessage"
INTERRUPT_AGENT = "InterruptAgent"
AGENT_CONTROL_TOOL_NAMES = frozenset({SPAWN_AGENT, SEND_AGENT_MESSAGE, INTERRUPT_AGENT})
MAX_DELEGATION_RESOURCES = 16


def require_unreserved_tool_name(name: str) -> None:
    """Agent control names stay reserved even when no child can be spawned."""
    if name in AGENT_CONTROL_TOOL_NAMES:
        raise ValueError(f"tool name is reserved for OURO Agent control: {name}")


@dataclass(frozen=True, slots=True)
class ToolSelection:
    mode: ToolSelectionMode = "all"
    names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        names = tuple(n.strip() for n in self.names)
        if any(not n for n in names) or len(set(names)) != len(names):
            raise ValueError("selected tool names must be nonempty and unique")
        if self.mode == "all" and names:
            raise ValueError("all tool selection cannot contain explicit names")
        object.__setattr__(self, "names", names)


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentProfileContent:
    name: str
    description: str
    system_prompt: str = ""
    tool_selection: ToolSelection = field(default_factory=ToolSelection)
    model: str | None = None
    approval_mode: ApprovalMode | None = None
    unattended: bool | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.name) <= 80:
            raise ValueError("Name must contain between 1 and 80 characters")
        if not 1 <= len(self.description) <= 500:
            raise ValueError("Description must contain between 1 and 500 characters")
        if len(self.system_prompt) > 20000:
            raise ValueError("Instructions must contain at most 20000 characters")
        if self.approval_mode is not None and self.approval_mode not in {
            "ask",
            "review",
            "full_auto",
        }:
            raise ValueError(f"invalid approval_mode: {self.approval_mode!r}")
        if self.unattended is not None and type(self.unattended) is not bool:
            raise ValueError("unattended must be a boolean or None")


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentProfile(AgentProfileContent):
    agent_id: str
    default_budget: RunBudget = field(default_factory=RunBudget)

    def __post_init__(self) -> None:
        super(AgentProfile, self).__post_init__()
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", self.agent_id):
            raise ValueError("agent_id must be a lowercase stable identifier")

    def snapshot(self) -> AgentDefinition:
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "description": self.description,
            "system_prompt": self.system_prompt,
            "tool_selection": {
                "mode": self.tool_selection.mode,
                "names": list(self.tool_selection.names),
            },
            "model": self.model,
            "approval_mode": self.approval_mode,
            "unattended": self.unattended,
            "default_budget": asdict(self.default_budget),
        }


@dataclass(frozen=True, slots=True)
class SpawnPolicy:
    allowed_agent_id_patterns: tuple[str, ...] = ("*",)
    allowed_model_patterns: tuple[str, ...] = ("*",)
    allowed_execution_modes: tuple[ExecutionMode, ...] = ("sync", "async")
    allow_write: bool = True
    allow_mcp: bool = True

    def __post_init__(self) -> None:
        for key in ("allowed_agent_id_patterns", "allowed_model_patterns"):
            values = tuple(v.strip() for v in getattr(self, key))
            if not values or not all(values):
                raise ValueError("spawn policy patterns must not be empty")
            if len(set(values)) != len(values):
                raise ValueError("spawn policy patterns must be unique")
            object.__setattr__(self, key, values)
        modes = self.allowed_execution_modes
        if not modes or len(set(modes)) != len(modes):
            raise ValueError("spawn policy execution modes must be nonempty and unique")

    @property
    def default_execution_mode(self) -> ExecutionMode:
        return "async" if "async" in self.allowed_execution_modes else "sync"

    def allows_agent(self, agent: str) -> bool:
        return any(fnmatchcase(agent, p) for p in self.allowed_agent_id_patterns)

    def allows_model(self, model: str | None) -> bool:
        return model is None or any(fnmatchcase(model, p) for p in self.allowed_model_patterns)

    def allows_tool(self, tool: ToolDefinition) -> bool:
        return (self.allow_write or tool.execution_effect in {"read_only", "control"}) and (
            self.allow_mcp or tool.source != "mcp"
        )

    def permits(self, agent: str, model: str, mode: str) -> bool:
        return (
            mode in self.allowed_execution_modes
            and self.allows_agent(agent)
            and self.allows_model(model)
        )


class AgentDefinition(TypedDict):
    agent_id: str
    name: str
    description: str
    system_prompt: NotRequired[str]
    model: NotRequired[str | None]
    approval_mode: NotRequired[ApprovalMode | None]
    unattended: NotRequired[bool | None]
    tool_selection: NotRequired[JsonObject]
    default_budget: NotRequired[JsonObject]


@dataclass(frozen=True, slots=True)
class DelegatedAuthority:
    workspace: str | None = None
    model: str | None = None
    approval_mode: ApprovalMode = "ask"
    unattended: bool = False
    effective_tools: tuple[JsonObject, ...] = ()
    constraints: JsonObject = field(default_factory=dict)

    @staticmethod
    def tool_identity(tool: ToolDefinition) -> JsonObject:
        return {
            "name": tool.name,
            "identity": tool.identity or tool.name,
            "source": tool.source,
            "effect": tool.execution_effect,
        }

    @classmethod
    def matches(cls, grant: JsonObject, tool: ToolDefinition) -> bool:
        return all(grant.get(k) == v for k, v in cls.tool_identity(tool).items())

    def requirement(self, tool: ToolDefinition) -> AuthorizationRequirement:
        for grant in self.effective_tools:
            if grant.get("name") == tool.name and self.matches(grant, tool):
                value = grant.get("requirement")
                if value == "allow":
                    return "allow"
                if value == "review":
                    return "review"
                if value == "ask":
                    return "ask"
        return "deny"


@dataclass(frozen=True, slots=True)
class DelegationRecord:
    root_session_id: str
    parent_session_id: str
    parent_run_id: str
    idempotency_key: str
    task: str
    definition: AgentDefinition
    delegation_id: str = field(default_factory=new_id)
    execution_mode: Literal["sync", "async"] = "sync"
    budget: RunBudget | None = None
    child_session_id: str | None = None
    status: Literal["requested", "running", "completed", "failed", "cancelled"] = "requested"
    result: JsonObject | None = None
    revision: int = 0
    authority: DelegatedAuthority = field(default_factory=DelegatedAuthority)
    parent_batch_id: str | None = None
    parent_tool_call_id: str | None = None
    closed: bool = False

    def request_identity(self) -> tuple[object, ...]:
        return (
            self.root_session_id,
            self.parent_session_id,
            self.parent_run_id,
            self.idempotency_key,
            self.task,
            self.definition,
            self.execution_mode,
            self.budget,
            self.authority,
            self.parent_batch_id,
            self.parent_tool_call_id,
        )

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from ..context import CompactionRecord, PreparedRequest
from ..driver import RunDriver
from ..session import SessionSnapshot
from ..tool import ToolDefinition
from ..values import JsonObject
from .provider import ModelProviderFactory
from .tools import ToolRuntimePort

type HookPoint = Literal[
    "on_input",
    "before_model_request",
    "before_tool_call",
    "after_tool_call",
    "on_turn_complete",
    "on_run_finished",
    "on_event",
]
type ToolCatalog = Mapping[str, ToolDefinition]
type CompactionStrategy = Callable[[PreparedRequest], Awaitable[CompactionRecord]]


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    description: str
    invoke: Callable[[SessionSnapshot, str], Awaitable[JsonObject]]
    owner_id: str = ""
    usage: str = ""
    options: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class StandaloneCommandSpec:
    name: str
    description: str
    invoke: Callable[
        [Callable[[str, str, str], Awaitable[str]], str | None, str], Awaitable[JsonObject]
    ]
    owner_id: str = ""
    usage: str = ""
    options: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class SkillPackage:
    name: str
    description: str
    location: str
    owner_id: str | None = None
    owner_name: str | None = None


@dataclass(frozen=True, slots=True)
class HookRegistration:
    point: HookPoint
    owner_id: str
    invoke: Callable[[SessionSnapshot, JsonObject], Awaitable[JsonObject | None]]
    priority: int = 0
    when_mode: str | None = None
    timeout_seconds: float = 5.0


@dataclass(frozen=True, slots=True)
class SessionModeSpec:
    mode_id: str
    owner_id: str
    exclusive_domain: str | None = None
    branch_policy: Literal["copy", "reset", "reject"] = "reset"
    projection_tags: tuple[str, ...] = ()


class CapabilitySnapshot(Protocol):
    @property
    def tools(self) -> ToolCatalog: ...
    @property
    def commands(self) -> Mapping[str, CommandSpec | StandaloneCommandSpec]: ...
    @property
    def skills(self) -> tuple[SkillPackage, ...]: ...
    def hooks_for(
        self, point: HookPoint, *, active_modes: frozenset[str] | None
    ) -> tuple[HookRegistration, ...]: ...
    def tool_runtime(self, name: str) -> ToolRuntimePort | None: ...
    def get_driver(self, driver_id: str) -> RunDriver: ...
    def get_provider(self, protocol: str) -> ModelProviderFactory: ...
    @property
    def compaction_strategies(self) -> tuple[str, ...]: ...
    def get_compaction(self, strategy_id: str) -> CompactionStrategy: ...
    def get_mode(self, mode_id: str) -> SessionModeSpec | None: ...
    def close(self) -> None: ...


class ExtensionHostPort(Protocol):
    def snapshot(self) -> CapabilitySnapshot: ...
    async def start(self) -> set[str]:
        """Open enabled packages and return the disabled owners for mode recovery."""
        ...

    async def close(self) -> None: ...

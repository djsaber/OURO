"""In-process extension contracts. Handlers receive a snapshot of the calling session."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

SDK_VERSION = 4

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
type Data = dict[str, Any]
type HookPoint = Literal[
    "on_input",
    "before_model_request",
    "before_tool_call",
    "after_tool_call",
    "on_turn_complete",
    "on_run_finished",
    "on_event",
]
type HookPhase = Literal["transform", "guard"]
type ApprovalMode = Literal["ask", "review", "full_auto"]
type Effect = Literal["control", "read_only", "state_changing", "unknown"]

_FORBIDDEN_PLUGIN_MCP_CONFIG_KEYS = frozenset(
    {
        "policy",
        "tool_policy_overrides",
        "trust_annotations",
        "tool_effect_overrides",
    }
)


@dataclass(frozen=True, slots=True)
class Session:
    session_id: str
    kind: str
    workspace: str | None
    modes: Mapping[str, Data]
    approval_mode: ApprovalMode
    unattended: bool
    active_run_id: str | None
    tokens_used: Callable[[str], int | None]
    activations: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ModeEdit:
    """Set the caller's mode state or release the mode with a null state."""

    mode_id: str
    state: Data | None
    exclusive: bool = True
    rotate: bool = False
    usage_binding: str | None = None
    context_delivered: bool = False


@dataclass(frozen=True, slots=True)
class Input:
    """A command input belongs to the same ordered batch as its siblings."""

    text: str
    role: Literal["user", "harness"] = "harness"
    tag: str | None = None
    driver_id: str | None = None
    mode: Literal["follow_up", "steer"] = "follow_up"


@dataclass(frozen=True, slots=True)
class Result:
    content: str | list[JsonValue]
    data: Data = field(default_factory=dict)
    is_error: bool = False
    edits: tuple[ModeEdit, ...] = ()
    inputs: tuple[Input, ...] = ()
    input_action: Literal["hold", "resume", "cancel"] | None = None
    run_action: Literal["stop", "continue"] | None = None
    notice: str | None = None

    def __post_init__(self) -> None:
        if self.input_action not in (None, "hold", "resume", "cancel"):
            raise ValueError("Invalid command input action")
        if len({item.mode for item in self.inputs}) > 1:
            raise ValueError("All inputs in a batch must use the same delivery mode")
        if len({item.driver_id for item in self.inputs}) > 1:
            raise ValueError("All inputs in a batch must use the same driver")
        if self.inputs and self.inputs[0].mode == "steer" and self.inputs[0].driver_id is not None:
            raise ValueError("Steering belongs to the active driver")


@dataclass(frozen=True, slots=True)
class Question:
    data: Data
    mode_id: str | None = None


@dataclass(frozen=True, slots=True)
class FileScope:
    """Pure, optional local-file scope covering a tool call's entire external effect."""

    additive: bool
    paths: tuple[str, ...] = ()
    # Populated only by the host, never trusted from a tool declaration.
    base_dir: str = ""
    resolved_paths: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ToolCall:
    """The submitted arguments and the decision's mode bindings survive a tool wait."""

    session: Session
    arguments: Data
    answer: Data | None = None
    question: Data | None = None
    request_activations: tuple[str, ...] = ()


type ToolHandler = Callable[[ToolCall], Awaitable[Result | Question]]
type CommandHandler = Callable[[Session, str], Awaitable[Result]]
type HookHandler = Callable[[Session, Data], Awaitable[Data | None]]


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    invoke: ToolHandler
    parameters: Data = field(default_factory=lambda: {"type": "object"}, kw_only=True)
    effect: Effect = field(default="unknown", kw_only=True)
    describe_file_scope: Callable[[Data], FileScope | None] | None = field(
        default=None, kw_only=True
    )
    exclusive: bool = field(default=False, kw_only=True)
    resumable: bool = field(default=False, kw_only=True)
    supports_unattended: bool = field(default=False, kw_only=True)
    parallel: bool = field(default=False, kw_only=True)
    ptc_by_default: bool = field(default=True, kw_only=True)
    result_schema: Data = field(default_factory=dict, kw_only=True)


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    description: str
    invoke: CommandHandler
    usage: str = ""
    options: tuple[tuple[str, str], ...] = ()


type GenerateText = Callable[[str, str, str], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class CommandContext:
    workspace: str | None
    generate: GenerateText


@dataclass(frozen=True, slots=True)
class StandaloneCommand:
    """A command that can request model text without creating a session."""

    name: str
    description: str
    invoke: Callable[[CommandContext, str], Awaitable[str | Result]]
    usage: str = ""
    options: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    location: str


@dataclass(frozen=True, slots=True)
class MCP:
    name: str
    config: Data

    def __post_init__(self) -> None:
        forbidden = sorted(_FORBIDDEN_PLUGIN_MCP_CONFIG_KEYS.intersection(self.config))
        if forbidden:
            raise ValueError(
                "Plugin-bundled MCP config cannot set user policy or trust fields: "
                + ", ".join(forbidden)
            )


@dataclass(frozen=True, slots=True)
class Capabilities:
    tools: tuple[Tool, ...] = ()
    commands: tuple[Command | StandaloneCommand, ...] = ()
    skills: tuple[Skill, ...] = ()
    mcp: tuple[MCP, ...] = ()
    dynamic_tools: Callable[[], tuple[Tool, ...]] | None = None


@dataclass(frozen=True, slots=True)
class Hook:
    point: HookPoint
    invoke: HookHandler
    priority: int = 0
    when_mode: str | None = None
    timeout_seconds: float = 5.0
    phase: HookPhase = field(default="guard", kw_only=True)

    def __post_init__(self) -> None:
        if self.phase not in {"transform", "guard"}:
            raise ValueError("hook phase must be 'transform' or 'guard'")
        if self.phase == "transform" and self.point != "before_tool_call":
            raise ValueError("phase='transform' is only valid for before_tool_call hooks")


@dataclass(frozen=True, slots=True)
class SessionMode:
    name: str
    exclusive_domain: str | None = None
    branch_policy: Literal["copy", "reset", "reject"] = "reset"
    projection_tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewCall:
    tool_call_id: str
    tool_name: str
    identity: str
    source: str
    effect: Effect
    batch_index: int
    file_scope: FileScope | None = None
    arguments: Data = field(default_factory=dict)
    metadata: Data = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ReviewInput:
    source: Literal["user", "task", "delegation", "plugin", "host"]
    text: str


@dataclass(frozen=True, slots=True)
class ReviewStep:
    tool_name: str
    effect: Effect
    is_error: bool
    summary: str


@dataclass(frozen=True, slots=True)
class ReviewContext:
    call: ReviewCall
    session_id: str
    session_kind: str
    workspace: str | None
    approval_mode: ApprovalMode
    unattended: bool
    active_modes: tuple[str, ...]
    batch: tuple[ReviewCall, ...] = ()
    batch_truncated: bool = False
    recent_inputs: tuple[ReviewInput, ...] = ()
    recent_steps: tuple[ReviewStep, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    decision: Literal["allow", "ask"]
    reason: str = ""

    def __post_init__(self) -> None:
        if self.decision not in {"allow", "ask"}:
            raise ValueError("review decision must be 'allow' or 'ask'")
        if not isinstance(self.reason, str):
            raise ValueError("review reason must be a string")


@dataclass(frozen=True, slots=True)
class ApprovalReviewer:
    invoke: Callable[[ReviewContext], Awaitable[ReviewDecision]]
    needs_context: bool = True

    async def review(self, context: ReviewContext) -> ReviewDecision:
        return await self.invoke(context)


@dataclass(frozen=True, slots=True)
class ModelRequest:
    request_id: str
    model: str
    system_prompt: str
    messages: tuple[Data, ...]
    tools: tuple[Data, ...]
    options: Data = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Chunk:
    kind: Literal[
        "text_delta",
        "reasoning_delta",
        "tool_call_delta",
        "continuation",
        "retry_scheduled",
        "done",
        "error",
    ]
    text: str = ""
    tool_call_delta: Data | None = None
    continuation: Data | None = None
    retry: Data | None = None
    completion: Data | None = None
    error_code: str | None = None
    usage: Data | None = None


type Provider = Callable[[ModelRequest], AsyncIterator[Chunk]]


@dataclass(frozen=True, slots=True)
class Response:
    response_id: str
    text: str
    has_tools: bool


@dataclass(frozen=True, slots=True)
class Call:
    name: str
    arguments: Data
    call_id: str


@dataclass(frozen=True, slots=True)
class Batch:
    suspended: bool
    results: tuple[Data, ...]


class DriverContext(Protocol):
    async def request_model(
        self, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> Response: ...
    async def execute_model_tools(self, response_id: str, *, checkpoint: Any) -> Batch: ...
    async def execute_tools(self, calls: tuple[Call, ...], *, checkpoint: Any) -> Batch: ...


@dataclass(frozen=True, slots=True)
class Resume:
    checkpoint: Any
    results: tuple[Data, ...]


@dataclass(frozen=True, slots=True)
class Finished:
    text: str
    response_id: str | None = None


@dataclass(frozen=True, slots=True)
class Suspended:
    """Return control after the host has recorded a durable tool wait."""


type Driver = Callable[[DriverContext, Resume | None], Awaitable[Finished | Suspended]]
type CompactionStrategy = Callable[[ModelRequest], Awaitable[str]]


class BackgroundService(Protocol):
    async def start(self) -> None: ...
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class EngineExtensions:
    providers: Mapping[str, Provider] = field(default_factory=dict)
    drivers: Mapping[str, Driver] = field(default_factory=dict)
    compactions: Mapping[str, CompactionStrategy] = field(default_factory=dict)
    approval_reviewers: Mapping[str, ApprovalReviewer] = field(default_factory=dict)
    services: tuple[BackgroundService, ...] = ()


@dataclass(frozen=True, slots=True)
class PluginRegistration:
    capabilities: Capabilities = field(default_factory=Capabilities)
    hooks: tuple[Hook, ...] = ()
    modes: tuple[SessionMode, ...] = ()
    extensions: EngineExtensions = field(default_factory=EngineExtensions)


@dataclass(frozen=True, slots=True)
class PluginContext:
    """Package-local resources and the callback for publishing a changed tool inventory."""

    owner_id: str
    package_dir: Path
    data_dir: Path
    config: Mapping[str, Any]
    invalidate_tools: Callable[[], None]
    home: Path
    credential: Callable[[str], str | None] = lambda slot: None

    def config_values(self) -> Data:
        """Return an independent JSON object for tools, commands and serialization."""
        return {key: _json_copy(value) for key, value in self.config.items()}


def _json_copy(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _json_copy(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_copy(item) for item in value]
    return value

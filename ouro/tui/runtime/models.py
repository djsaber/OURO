"""Immutable records for engine data and window configuration intent."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from ouro.config import EndpointReasoningConfig, ProviderProtocol, ProviderType
from ouro.config.models import AvailableModel, ModelReasoningState
from ouro.config.plugin_settings import InstalledPlugin
from ouro.config.views import MCPServerConfigView, MCPTransportInput, PermissionConfigView
from ouro.kernel.context import ContextBudget
from ouro.kernel.delegation import ExecutionMode
from ouro.kernel.message import MessageRecord
from ouro.kernel.permissions import ToolPolicyOverride, resolve_policy_override
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import ApprovalMode as SessionApprovalMode
from ouro.kernel.session import SessionInputMode, SessionLineage, SessionStatus
from ouro.kernel.task import AgentTaskTarget
from ouro.kernel.tool import CallStatus, ExternalToolEffect, ToolEffect, ToolExecutionMode
from ouro.kernel.usage import UsageSummary
from ouro.kernel.values import now
from ouro.serialization import ToolSource
from ouro.tui.runtime.status import RuntimeActivity, SupervisorRunStatus

type RuntimeToolCallStatus = CallStatus | Literal["streaming", "cancelling"]


RUNTIME_TOOL_ARGUMENT_TAIL_MAX_CHARS = 256


InteractionKind = Literal["approval", "question"]


@dataclass(frozen=True, slots=True)
class PendingInteraction:
    kind: InteractionKind
    run_id: str
    tool_call_id: str
    tool_name: str
    session_id: str
    batch_id: str
    attempt: int
    request: object | None = None
    delegation_id: str | None = None
    agent_name: str | None = None
    wait_id: str | None = None

    @property
    def is_subagent(self) -> bool:
        return self.delegation_id is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeToolCallActivity:
    id: str
    name: str
    status: RuntimeToolCallStatus
    index: int
    run_id: str | None = None
    batch_id: str | None = None
    turn_id: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    argument_stream_tail: str | None = None
    result_data: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False
    requested_at: datetime | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ContextMetrics:
    estimated_input_tokens: int
    estimated_fixed_tokens: int
    budget: ContextBudget | None = None

    @property
    def input_budget_tokens(self) -> int | None:
        return self.budget.input_tokens if self.budget else None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionContextStatus:
    context_id: str
    session_id: str
    run_id: str
    model_route: str | None = None
    response_message_id: str | None = None
    provider_id: str | None = None
    endpoint_id: str | None = None
    model_id: str | None = None
    prepared_at: datetime
    completed_at: datetime | None = None
    interrupted_at: datetime | None = None
    metrics: ContextMetrics
    provider_reported_input_tokens: int | None = None
    provider_reported_cache_read_tokens: int | None = None
    active_compaction_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeActivitySnapshot:
    history_epoch: int = 0
    session_id: str
    run_id: str | None = None
    status: SupervisorRunStatus
    activity: RuntimeActivity
    tool_calls: tuple[RuntimeToolCallActivity, ...] = ()
    model_attempt: int | None = None
    model_max_attempts: int | None = None
    context_status: SessionContextStatus | None = None
    effective_context_metrics: ContextMetrics | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentInteractionSummary:
    kind: Literal["approval", "user_input"]
    tool_call_id: str
    tool_name: str
    request_id: str
    requested_at: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentTreeNode:
    revision: int
    delegation_id: str
    root_session_id: str
    session_id: str
    parent_session_id: str
    parent_run_id: str
    child_run_id: str | None = None
    parent_batch_id: str | None = None
    parent_tool_call_id: str | None = None
    agent_id: str
    agent_name: str
    nickname: str | None = None
    task_description: str
    status: str
    execution_mode: ExecutionMode
    control_state: Literal["open", "closed"]
    usage: UsageSummary = field(default_factory=UsageSummary)
    budget: RunBudget = field(default_factory=RunBudget)
    pending_interactions: tuple[AgentInteractionSummary, ...] = ()
    delivery_status: Literal["pending", "delivered", "skipped", "failed"] | None = None
    activity: RuntimeActivitySnapshot | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentTreeSnapshot:
    root_session_id: str
    revision: int
    nodes: tuple[AgentTreeNode, ...] = ()
    root_usage: UsageSummary = field(default_factory=UsageSummary)
    active_count: int = 0
    waiting_count: int = 0
    terminal_count: int = 0
    pending_interaction_count: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class CompactionRecord:
    compaction_id: str
    through_message_id: str
    covered_message_count: int
    estimated_tokens_before: int | None = None
    metrics_after: dict[str, Any] | None = None
    duration_seconds: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class EventRecord:
    session_id: str
    run_id: str | None = None
    turn_id: str | None = None
    history_epoch: int = 0
    sequence: int
    kind: str
    created_at: datetime = field(default_factory=now)
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionHeader:
    session_id: str
    title: str
    kind: Literal["primary", "subagent"] = "primary"
    namespace: str = "default"
    root_session_id: str = ""
    parent_session_id: str | None = None
    delegation_id: str | None = None
    lineage: SessionLineage | None = None
    workspace: str | None = None
    model_route: str | None = None
    status: SessionStatus = "idle"
    active_run_id: str | None = None
    archived: bool = False
    pinned: bool = False
    title_source: str = "fallback"
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def side_source_id(self) -> str | None:
        return self.lineage.source_id if self.lineage and self.lineage.kind == "side" else None

    @property
    def agent_root_session_id(self) -> str:
        return self.session_id if self.kind == "primary" else self.root_session_id


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionView(SessionHeader):
    reasoning: ReasoningRequest = field(default_factory=ReasoningRequest)
    approval_mode: SessionApprovalMode = "ask"
    unattended: bool = False
    history_epoch: int = 0
    active_compaction_id: str | None = None
    active_modes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionCatalogEntry(SessionHeader):
    last_activity_at: datetime | None = None
    recent_run_id: str | None = None
    message_count: int = 0

    catalog_status: str
    catalog_error: str | None = None
    last_message_preview: str = ""
    run_count: int = 0
    resource_count: int = 0
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionSummary:
    """One persisted compaction summary and its state at the query boundary."""

    session_id: str
    compaction_id: str
    created_at: datetime
    trigger: Literal["manual", "auto"]
    summary: str
    active: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionHistoryAnchor:
    """The retained range of canonical messages in one history epoch."""

    history_epoch: int
    first_sequence: int
    last_sequence: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionHistoryWindow:
    """A history page with complete model turns and their presentation records."""

    session_id: str
    history_epoch: int
    messages: tuple[MessageRecord, ...] = ()
    runs: tuple[RunRecord, ...] = ()
    compactions: tuple[CompactionRecord, ...] = ()
    next_before_seq: int | None = None


@dataclass(frozen=True, slots=True)
class QueuedInput:
    input_id: str
    payload: dict[str, Any]
    mode: SessionInputMode
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionBranchResult:
    session: SessionView
    source_session_id: str
    source_message_id: str | None = None
    message_id_map: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class RunResult:
    run: RunRecord
    final_text: str = ""
    usage: dict[str, int | float] | None = None
    had_tool_error: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionObservationSnapshot:
    session: SessionView
    recent_run_id: str | None = None
    message_count: int = 0
    effective_metrics: ContextMetrics | None = None
    request_id: str | None = None
    request_started_at: datetime | None = None
    reasoning_ended_at: datetime | None = None
    messages: tuple[MessageRecord, ...] = ()
    runs: tuple[RunRecord, ...] = ()
    active_tool_calls: tuple[RuntimeToolCallActivity, ...] = ()
    pending_interactions: tuple[PendingInteraction, ...] = ()
    compactions: tuple[CompactionRecord, ...] = ()
    queued_inputs: tuple[QueuedInput, ...] = ()
    text: str = ""
    reasoning: str = ""
    context_status: SessionContextStatus | None = None
    next_before_seq: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionObservationBatch:
    session_id: str
    history_epoch: int
    snapshot: SessionObservationSnapshot | None = None
    events: tuple[EventRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskConfiguration:
    schedule: TaskSchedule
    target: AgentTaskTarget
    title: str | None = None

    def __post_init__(self) -> None:
        if self.title and len(self.title) > 160:
            raise ValueError("Task titles may contain up to 160 characters")
        if not 1 <= len(self.target.prompt) <= 100000:
            raise ValueError("A task requires a prompt of up to 100000 characters")
        if not self.target.workspace or not self.target.model:
            raise ValueError("A task requires a workspace and model")


@dataclass(frozen=True, slots=True)
class TaskCounts:
    waiting: int = 0
    running: int = 0
    paused: int = 0
    completed: int = 0
    failed: int = 0
    interrupted: int = 0
    awaiting_approval: int = 0
    completed_executions: int = 0
    failed_executions: int = 0


TUI_SAFE_APPROVAL_CYCLE: tuple[SessionApprovalMode, ...] = ("ask", "review")


@dataclass(frozen=True, slots=True)
class McpServerStatus:
    server_id: str
    name: str
    transport: str
    status: str
    tool_count: int = 0
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TuiDailyUsage:
    date: str
    request_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class TuiSystemStatus:
    workspace: str | None = None
    model_names: tuple[str, ...] = ()
    model_count: int = 0
    skill_count: int = 0
    skill_names: tuple[str, ...] = ()
    plugin_active_count: int = 0
    plugin_total_count: int = 0
    plugin_issue_count: int = 0
    plugin_active_names: tuple[str, ...] = ()
    mcp_connected_count: int = 0
    mcp_total_count: int = 0
    mcp_tool_count: int = 0
    mcp_connecting_count: int = 0
    mcp_failed_count: int = 0
    usage_request_count: int = 0
    usage_input_tokens: int = 0
    usage_output_tokens: int = 0
    usage_cache_read_tokens: int = 0
    usage_daily: tuple[TuiDailyUsage, ...] = ()
    task_counts: TaskCounts = field(default_factory=TaskCounts)
    task_error: str | None = None


@dataclass(frozen=True, slots=True)
class TuiProviderConfiguration:
    """Supplier-level configuration intent collected by the TUI."""

    display_name: str
    provider_type: ProviderType
    base_url: str | None
    api_path: str | None
    api_key: str | None
    api_key_env: str | None
    timeout: float
    headers: dict[str, object] | None = field(default=None, repr=False)
    provider_options: dict[str, object] | None = None
    enabled: bool = True
    make_default: bool = False
    auth_driver: str | None = None
    protocol: ProviderProtocol | None = None


@dataclass(frozen=True, slots=True)
class TuiEndpointConfiguration:
    """One provider-owned callable endpoint collected by the TUI."""

    display_name: str | None
    model_id: str
    context_window: int
    max_output_tokens: int | None
    supports_tools: bool = True
    supports_image_input: bool = False
    supports_audio_input: bool = False
    supports_video_input: bool = False
    supports_inline_system_messages: bool = False
    supports_streaming: bool = True
    supports_structured_output: bool = True
    reasoning_text_field: Literal["reasoning_content", "reasoning"] | None = None
    reasoning: EndpointReasoningConfig | None = None
    request_options: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class TuiToolConfiguration:
    name: str
    display_name: str
    source: ToolSource | Literal["unavailable"]
    effect: ToolEffect
    plugin_id: str | None
    plugin_name: str | None
    plugin_policy_override: ToolPolicyOverride | None
    policy_override: ToolPolicyOverride | None
    available: bool = True
    identity: str | None = None
    ptc_by_default: bool = True
    mcp_server_id: str | None = None
    mcp_tool_name: str | None = None
    mcp_server_policy_override: ToolPolicyOverride | None = None

    @property
    def canonical_identity(self) -> str:
        return self.identity or self.name

    @property
    def is_user_mcp(self) -> bool:
        return self.plugin_id is None and (self.source == "mcp" or self.mcp_server_id is not None)

    @property
    def inherited_policy(self) -> ToolPolicyOverride | None:
        return self.plugin_policy_override if self.plugin_id else self.mcp_server_policy_override

    @property
    def inherited_source(self) -> Literal["plugin", "mcp"] | None:
        if self.plugin_id and self.plugin_policy_override:
            return "plugin"
        if self.mcp_server_id and self.mcp_server_policy_override:
            return "mcp"
        return None

    @property
    def effective_policy(self) -> ToolPolicyOverride | None:
        return resolve_policy_override(self.policy_override, self.inherited_policy)


@dataclass(frozen=True, slots=True)
class ToolApprovalCatalog:
    permissions: PermissionConfigView
    reviewers: tuple[str, ...]
    plugins: tuple[InstalledPlugin, ...]
    mcp_servers: tuple[MCPServerConfigView, ...]
    tools: tuple[TuiToolConfiguration, ...]


@dataclass(frozen=True, slots=True)
class TuiToolExecutionConfiguration:
    mode: ToolExecutionMode | None = None
    max_concurrency: int | None = None
    max_output_chars: int | None = None
    ptc_enabled: bool | None = None
    ptc_tools: dict[str, bool | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TuiAgentRuntimeConfiguration:
    allowed_model_patterns: tuple[str, ...] | None = None
    allowed_execution_modes: dict[ExecutionMode, bool] | None = None
    allow_write: bool | None = None
    allow_mcp: bool | None = None


@dataclass(frozen=True, slots=True)
class TuiMCPServerConfiguration:
    server_id: str | None
    name: str
    transport: MCPTransportInput
    target: str | None
    args: list[str] | None
    env: dict[str, str] | None
    inherit_env: list[str] | None
    cwd: str | None
    headers: dict[str, str] | None
    credential_refs: dict[str, str] | None
    enabled: bool
    auto_start: bool
    auto_reconnect: bool
    max_reconnect_attempts: int
    reconnect_backoff_seconds: float
    timeout_seconds: float
    health_check_interval_seconds: float
    policy: ToolPolicyOverride | None = None
    tool_policy_overrides: dict[str, ToolPolicyOverride] | None = None
    trust_annotations: bool = False
    tool_effect_overrides: dict[str, ExternalToolEffect] | None = None


@dataclass(frozen=True, slots=True)
class TuiPluginInstallConfiguration:
    source: str
    ref: str | None = None
    subdirectory: str | None = None


@dataclass(frozen=True, slots=True)
class TuiCompactionConfiguration:
    strategy_id: str
    fallback_strategy_id: str | None
    trigger_ratio: float
    target_ratio: float
    model_key: str | None
    temperature: float | None
    max_output_tokens: int | None
    reasoning: ReasoningRequest | None
    auto_enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class TuiSessionControlStatus:
    mode_id: str
    label: str


@dataclass(frozen=True, slots=True)
class TuiPluginCommandExecution:
    content: str
    data: Mapping[str, object]
    command_notice: str | None = None
    run_results: tuple[RunResult, ...] = ()


@dataclass(frozen=True, slots=True)
class TuiBootstrap:
    models: tuple[AvailableModel, ...]
    current_model: AvailableModel
    system_status: TuiSystemStatus = TuiSystemStatus()


@dataclass(frozen=True, slots=True)
class LoadedSession:
    snapshot: SessionObservationSnapshot
    session_controls: tuple[TuiSessionControlStatus, ...] = ()
    approval_mode: SessionApprovalMode = "ask"
    unattended: bool = False
    reasoning_state: ModelReasoningState | None = None


@dataclass(frozen=True, slots=True)
class TuiDraftConfiguration:
    """Model and policy choices for a new conversation."""

    model: str | None = None
    reasoning: ReasoningRequest = field(default_factory=ReasoningRequest)
    approval_mode: SessionApprovalMode = "ask"
    unattended: bool = False


@dataclass(frozen=True, slots=True)
class TuiNewSession:
    model: AvailableModel
    initial_model: str | None
    workspace: str | None
    configuration: TuiDraftConfiguration | None = None
    warnings: tuple[str, ...] = ()

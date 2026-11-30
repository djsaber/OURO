from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from ouro.core.agents import AgentCatalogSnapshot
from ouro.core.approvals import SessionApprovalMode
from ouro.core.base import Metadata, MetadataField, OuroModel, VersionedOuroModel, new_id, utc_now
from ouro.core.context_selection import ContextSelection
from ouro.core.harness_calls import HarnessCallSnapshot
from ouro.core.interactions import SessionInteractionMode
from ouro.core.message_semantics import SemanticTag
from ouro.core.plugin_contracts import PluginClass
from ouro.core.reasoning import ReasoningRequest
from ouro.core.run_budget import RunBudgetPolicy
from ouro.core.run_drivers import DriverCheckpoint, RunDriverBinding
from ouro.core.session_controls import (
    RunControlBinding,
    SessionControlState,
    SessionControlTransitionRequest,
    SessionInputMode,
    SessionInputRole,
)
from ouro.core.tool_batches import ToolBatchHead

RunStatus = Literal[
    "queued",
    "running",
    "waiting_user",
    "waiting_approval",
    "waiting_child",
    "completed",
    "aborted",
    "failed",
    "paused",
    "recoverable",
]
TOOL_WAIT_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {"waiting_user", "waiting_approval", "waiting_child"}
)
ACTIVE_RUN_STATUSES: frozenset[RunStatus] = TOOL_WAIT_RUN_STATUSES | {"queued", "running"}
RESUMABLE_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {"aborted", "failed", "paused", "recoverable"}
)
RunKind = Literal["agent", "compaction"]
RunOrigin = Literal["user", "follow_up", "replay", "host", "plugin", "delegation"]

SessionStatus = Literal["idle", "running", "waiting_user", "waiting_approval", "failed"]
DEFAULT_SESSION_TITLE = "New conversation"
SessionTitleSource = Literal["placeholder", "fallback", "generated", "user"]
RunPhase = Literal[
    "model_streaming",
    "tool_preflight",
    "human_interaction",
    "tool_execution",
    "subagent_join",
    "result_commit",
]
RunContinuationState = Literal["pending", "resolved"]


class RunOutcome(OuroModel):
    """Bounded terminal Run projection shared by extension control surfaces."""

    harness: HarnessCallSnapshot | None = None
    session_id: str
    run_id: str
    status: RunStatus
    origin: RunOrigin
    final_text: str = ""
    error: str | None = None
    usage: dict[str, int | float] = Field(default_factory=dict)
    tool_call_count: int | None = Field(default=None, ge=0)
    automatic_continuation: bool | None = None


class RunContinuationControllerRef(OuroModel):
    plugin_id: str
    policy_id: str
    version: str
    plugin_class: PluginClass = "user"
    release_id: str | None = None
    package_digest: str | None = None
    generation_id: str
    execution_contract_hash: str
    active_when_controller_id: str | None = None
    activation_id: str | None = None

    @model_validator(mode="after")
    def validate_activation_binding(self) -> Self:
        if (self.active_when_controller_id is None) is not (self.activation_id is None):
            raise ValueError(
                "activation-bound continuation requires both controller and activation ids"
            )
        return self

    @property
    def canonical_id(self) -> str:
        return f"{self.plugin_id}/continuation_policies/{self.policy_id}"


class RunContinuationSettlementPlan(OuroModel):
    """Durable policy decision staged without process-local generation identity."""

    plugin_id: str
    policy_id: str
    execution_contract_hash: str
    action: Literal["continue", "complete", "pause", "fail"]
    prompt: str | None = None
    mode: SessionInputMode = "follow_up"
    title: str | None = None
    role: SessionInputRole = "harness"
    semantic_tag: SemanticTag | None = None
    coalesce_key: str | None = Field(default=None, min_length=1, max_length=128)
    reason: str | None = None
    session_control_transitions: list[SessionControlTransitionRequest] = Field(default_factory=list)
    harness: HarnessCallSnapshot | None = None
    released_activation_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_action_payload(self) -> Self:
        if self.action == "continue":
            if self.prompt is None or not self.prompt.strip():
                raise ValueError("continue settlement plan requires a non-empty prompt")
            if self.session_control_transitions:
                raise ValueError(
                    "continue settlement plan cannot contain Session control transitions"
                )
        elif self.prompt is not None:
            raise ValueError(f"{self.action} settlement plan cannot contain a prompt")
        return self


class RunContinuationCheckpoint(OuroModel):
    decision_id: str = Field(default_factory=lambda: new_id("decision"))
    queue_id: str = Field(default_factory=lambda: new_id("queued"))
    state: RunContinuationState = "pending"
    controllers: list[RunContinuationControllerRef] = Field(default_factory=list)
    settlement_plan: RunContinuationSettlementPlan | None = None
    action: Literal["continue", "complete", "pause", "fail"] | None = None
    selected_controller_id: str | None = None
    reason: str | None = None
    resolved_at: datetime | None = None
    settlement_diagnostics: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_settlement_lifetime(self) -> Self:
        if self.state == "resolved" and self.settlement_plan is not None:
            raise ValueError("resolved continuation cannot retain its settlement plan")
        return self

    def resolved(
        self,
        *,
        action: str,
        controller_id: str | None = None,
        reason: str | None = None,
        diagnostics: tuple[str, ...] = (),
    ) -> RunContinuationCheckpoint:
        return self.model_copy(
            update={
                "state": "resolved",
                "action": action,
                "selected_controller_id": controller_id,
                "reason": reason,
                "resolved_at": utc_now(),
                "settlement_plan": None,
                "settlement_diagnostics": diagnostics,
            }
        )


class SessionContinuationRequest(OuroModel):
    """One accepted request to continue work at a specific Session boundary."""

    request_id: str
    history_epoch: int = Field(ge=0)
    control_revision: int = Field(ge=0)

    def is_current(self, session: SessionRecord) -> bool:
        return (
            session.continuation_request == self
            and session.history_epoch == self.history_epoch
            and session.controls.revision == self.control_revision
        )


class SessionRecord(VersionedOuroModel):
    schema_version: Literal[6] = 6
    session_id: str = Field(default_factory=lambda: new_id("ses"))
    harness_version: str = Field(
        default_factory=lambda: new_id("harness"), pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
    )
    history_epoch: int = Field(default=0, ge=0)
    namespace: str = Field(default="default", min_length=1, max_length=128)
    root_session_id: str | None = None
    parent_session_id: str | None = None
    context_source_session_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    session_kind: Literal["primary", "subagent"] = "primary"
    delegation_id: str | None = None
    forked_from_message_id: str | None = None
    forked_from_run_id: str | None = None
    title: str = DEFAULT_SESSION_TITLE
    title_source: SessionTitleSource = "fallback"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    last_activity_at: datetime = Field(default_factory=utc_now)
    archived: bool = False
    pinned: bool = False
    workspace: str | None = None
    current_model: str | None = None
    reasoning_request: ReasoningRequest = Field(default_factory=ReasoningRequest)
    approval_mode: SessionApprovalMode = "inherit"
    interaction_mode: SessionInteractionMode = "interactive"
    controls: SessionControlState = Field(default_factory=SessionControlState)
    context_selection: ContextSelection = Field(default_factory=ContextSelection)
    status: SessionStatus = "idle"
    active_run_id: str | None = None
    continuation_request: SessionContinuationRequest | None = None
    last_message_id: str | None = None
    last_commit_id: str | None = None
    last_run_id: str | None = None
    message_count: int = 0
    run_count: int = Field(default=0, ge=0)
    resource_count: int = Field(default=0, ge=0)
    pending_input_ids: tuple[str, ...] = ()
    tags: list[str] = Field(default_factory=list)
    metadata: Metadata = MetadataField

    @model_validator(mode="after")
    def validate_session_identity(self) -> Self:
        if len(set(self.pending_input_ids)) != len(self.pending_input_ids):
            raise ValueError("Session pending input identities must be unique")
        if self.root_session_id is None:
            self.root_session_id = self.session_id
        if self.session_kind == "primary":
            if self.delegation_id is not None:
                raise ValueError("primary session cannot carry delegation_id")
        elif (
            self.delegation_id is None
            or self.parent_session_id is None
            or self.root_session_id == self.session_id
        ):
            raise ValueError(
                "subagent session requires distinct root, parent, and delegation identity"
            )
        return self

    @property
    def agent_root_session_id(self) -> str:
        """Return the durable Agent aggregate owned by this Session.

        Primary forks retain their lineage in ``root_session_id``, but each
        primary Session owns an independent Agent tree. Subagent Sessions keep
        pointing at the primary Session that owns their Delegation records.
        """

        if self.session_kind == "primary":
            return self.session_id
        assert self.root_session_id is not None
        return self.root_session_id


class RunRequestCounts(OuroModel):
    """Narrow dispatch projection for shared budgets; RunRecord owns the counters."""

    run_id: str
    model_round_count: int = Field(ge=0)
    summary_request_count: int = Field(ge=0)


class RunRecord(VersionedOuroModel):
    schema_version: Literal[12] = 12
    history_epoch: int = Field(default=0, ge=0)
    run_id: str = Field(default_factory=lambda: new_id("run"))
    session_id: str
    kind: RunKind = "agent"
    origin: RunOrigin = "user"
    parent_run_id: str | None = None
    initiator_id: str | None = None
    status: RunStatus = "queued"
    phase: RunPhase = "model_streaming"
    trigger: str = "user"
    started_at: datetime = Field(default_factory=utc_now)
    ended_at: datetime | None = None
    model: str | None = None
    model_endpoint_id: str | None = None
    pending_approval_id: str | None = None
    active_tool_batch: ToolBatchHead | None = None
    abort_requested: bool = False
    error: str | None = None
    error_code: str | None = None
    model_round_count: int = Field(default=0, ge=0)
    summary_request_count: int = Field(default=0, ge=0)
    current_request_id: str | None = None
    current_compaction_id: str | None = None
    continuation: RunContinuationCheckpoint | None = None
    driver: RunDriverBinding = Field(default_factory=RunDriverBinding)
    driver_checkpoint: DriverCheckpoint | None = None
    agent_catalog: AgentCatalogSnapshot | None = None
    metadata: Metadata = MetadataField

    @property
    def needs_recovery(self) -> bool:
        """Whether execution or a terminal settlement still owns pending work."""
        return (
            self.status in ACTIVE_RUN_STATUSES
            or (
                self.status in RESUMABLE_RUN_STATUSES
                and self.active_tool_batch is not None
                and self.active_tool_batch.phase != "completed"
            )
            or (
                self.kind == "agent"
                and self.continuation is not None
                and self.continuation.state == "pending"
            )
        )

    @property
    def has_recorded_extension_binding(self) -> bool:
        """An empty generation list also records a completed catalog binding."""
        return "extension_generations" in self.metadata

    def metadata_with_extension_binding(
        self, catalog_id: str, generation_metadata: Callable[[], list[dict[str, object]]]
    ) -> Metadata:
        metadata = dict(self.metadata)
        if (
            not self.has_recorded_extension_binding
            or metadata.get("extension_catalog_id") != catalog_id
        ):
            metadata["extension_catalog_id"] = catalog_id
            metadata["extension_generations"] = generation_metadata()
        return metadata

    @property
    def has_pending_continuation(self) -> bool:
        checkpoint = self.continuation
        return (
            self.kind == "agent"
            and self.status not in ACTIVE_RUN_STATUSES
            and checkpoint is not None
            and checkpoint.state != "resolved"
        )

    @property
    def budget_policy(self) -> RunBudgetPolicy | None:
        """Decode the persisted budget; the caller owns its effective-policy selection."""
        raw = self.metadata.get("run_budget")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("Run has invalid budget metadata")
        return RunBudgetPolicy.model_validate(raw)

    @property
    def control_bindings(self) -> tuple[RunControlBinding, ...]:
        return tuple(
            RunControlBinding.model_validate(item)
            for item in self.metadata.get("session_control_snapshot", {}).get("activations", ())
        )

from __future__ import annotations

from collections.abc import Awaitable, Callable, Container, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ouro.application.agents.recovery import AgentRecoveryService
from ouro.application.models.requests import ModelRequestPorts, RunModelRequests
from ouro.application.runs.drivers import NativeRunDriverContext
from ouro.application.runs.lifecycle import RunLifecycle
from ouro.application.runtime.resources import (
    RunResources,
    RuntimeRegistries,
    continuation_checkpoint,
)
from ouro.application.session_controls import require_available_controls
from ouro.application.tool_calls import ToolCallCoordinator
from ouro.config.tool_execution import ToolExecutionConfig
from ouro.core.adapter import RuntimeAdapter
from ouro.core.agents import DelegationRecord
from ouro.core.callbacks import run_blocking
from ouro.core.cancellation import AbortSignal
from ouro.core.context_providers import RequestProviders
from ouro.core.inner_loop import InnerAgentLoop
from ouro.core.redaction import redact_text
from ouro.core.results import RunResult
from ouro.core.run_budget import RunBudgetPolicy
from ouro.core.session_commits import SessionCommitConflict
from ouro.core.session_controller_registry import SessionControllerRegistry
from ouro.core.state import ACTIVE_RUN_STATUSES, RunRecord, SessionRecord
from ouro.core.tool_requests import (
    DriverToolBatchRequest,
    ModelToolBatchRequest,
    ToolBatchHandlingResult,
)
from ouro.core.tools import PermissionMode
from ouro.core.turn_policies import TurnPolicyEvaluation
from ouro.tools import ToolExecutor, ToolRegistry

if TYPE_CHECKING:
    from ouro.application.runtime.extensions import RuntimeCapabilities
    from ouro.application.runtime.resources import RuntimeHostBindings


@dataclass
class RunDriverExecution:
    """Invoke a Driver with one Run's model stream, tool selection and recovery position."""

    runs: RunLifecycle
    host: RuntimeHostBindings
    model_ports: ModelRequestPorts
    registries: RuntimeRegistries
    refresh_skills: Callable[[], Awaitable[None]]
    permissions: Callable[[], tuple[Mapping[str, PermissionMode], Mapping[str, PermissionMode]]]
    root_budget_for_run: Callable[[RunRecord], RunBudgetPolicy]
    tool_execution_config: ToolExecutionConfig
    is_aborted: Callable[[str, str], bool]
    refresh_configuration: Callable[[], Awaitable[None]]
    has_pending_steering: Callable[[str], bool]
    evaluate_completion: Callable[..., Awaitable[TurnPolicyEvaluation]]
    default_workspace: str | None
    _resources: dict[str, RunResources] = field(default_factory=dict, init=False)

    def bound_run_ids(self) -> tuple[str, ...]:
        return tuple(self._resources)

    def delegation_budget(self, run_id: str) -> RunBudgetPolicy | None:
        return self._resources[run_id].budget

    def agent_prompt(self, run_id: str) -> str:
        return self._resources[run_id].agent_prompt

    def _load_authority(self, run: RunRecord) -> tuple[SessionRecord, DelegationRecord | None]:
        store = self.runs.store
        session = store.load_session_record(run.session_id)
        return session, AgentRecoveryService(store).load_run_delegation(session, run)

    async def bind_start(
        self,
        run: RunRecord,
        snapshot: RuntimeCapabilities | None,
        default_budget: RunBudgetPolicy,
    ) -> RunRecord:
        resources = self._resources.get(run.run_id)
        if resources is None:
            resources = RunResources()
            self._resources[run.run_id] = resources
        resources.bind_snapshot(
            snapshot, self.registries.tools, lambda: self.active_controllers(run.run_id)
        )
        try:
            session, relation = await run_blocking(self._load_authority, run)
            resources.bind_delegation(relation)
            if snapshot is None:
                metadata = dict(run.metadata)
            else:
                require_available_controls(session.controls, snapshot.session_controllers)
                metadata = run.metadata_with_extension_binding(
                    snapshot.catalog_id, snapshot.generation_metadata
                )
            if relation is None:
                metadata.setdefault("run_budget", default_budget.model_dump(mode="json"))
            update: dict[str, object] = {"metadata": metadata}
            if snapshot is not None:
                metadata["session_control_snapshot"] = session.controls.run_snapshot(0)
                resources.controller_ids = frozenset(
                    activation.controller_id for activation in session.controls.activations
                )
                if run.kind == "agent":
                    update["continuation"] = continuation_checkpoint(
                        run, snapshot, session.controls
                    )
            return run.model_copy(update=update)
        except BaseException:
            self.release_resources(run.run_id)
            raise

    async def bind_recovery(self, run: RunRecord) -> None:
        resources = self._resources.get(run.run_id)
        if resources is None:
            resources = RunResources()
        session, relation = await run_blocking(self._load_authority, run)
        resources.bind_delegation(relation)
        if run.agent_catalog is not None and self.host.agents is not None:
            resources.bind_agent_catalog(run.agent_catalog)
        if resources.snapshot is not None or resources.host_tools is not None:
            return
        await self.host.synchronize()
        snapshot = self.host.catalog.snapshot() if self.host.catalog else None
        resources.bind_snapshot(
            snapshot, self.registries.tools, lambda: self.active_controllers(run.run_id)
        )
        self._resources[run.run_id] = resources
        try:
            resources.bind_controls(session.controls)
        except BaseException:
            self.release_resources(run.run_id)
            raise

    def update_active_permissions(self) -> None:
        permissions, plugin_permissions = self.permissions()
        for resources in self._resources.values():
            if resources.tool_calls is not None:
                resources.tool_calls.executor.replace_permission_overrides(
                    permissions, plugin_permissions
                )

    def release_resources(self, run_id: str) -> None:
        resources = self._resources.pop(run_id, None)
        if resources is not None and (snapshot := resources.snapshot) is not None:
            del resources  # A failing close must not retain the Run through its traceback.
            snapshot.close()

    def snapshot_for_run(self, run_id: str | None) -> RuntimeCapabilities | None:
        resources = self._resources.get(run_id) if run_id is not None else None
        return resources.snapshot if resources is not None else None

    def active_controllers(self, run_id: str) -> set[str]:
        resources = self._resources.get(run_id)
        return set(resources.controller_ids) if resources is not None else set()

    def tools_for_run(self, run_id: str) -> ToolRegistry:
        def active_controller_ids() -> set[str]:
            return self.active_controllers(run_id)

        resources = self._resources.get(run_id)
        if resources is None:
            return self.registries.tools.scoped(active_controller_ids)
        return resources.select_tools(self.registries.tools, active_controller_ids)

    def tool_calls_for_run(self, run_id: str) -> ToolCallCoordinator:
        resources = self._resources.get(run_id)
        if resources is None:
            resources = RunResources()
            self._resources[run_id] = resources
        execution_config = self.tool_execution_config
        permissions, plugin_permissions = self.permissions()
        current = resources.tool_calls
        if (
            current is not None
            and current.execution_config == execution_config
            and current.executor.permission_overrides == permissions
            and current.executor.plugin_permission_overrides == plugin_permissions
        ):
            return current
        tools = self.tools_for_run(run_id)
        policies = (
            resources.snapshot.tool_policies
            if resources.snapshot is not None
            else self.registries.tool_policies
        )
        coordinator = ToolCallCoordinator(
            executor=ToolExecutor(
                tools,
                permission_overrides=permissions,
                plugin_permission_overrides=plugin_permissions,
                permission_floors={
                    reference.public_name: reference.minimum_permission_mode
                    for reference in resources.tool_refs
                },
            ),
            registry=tools,
            events=self.runs.events,
            runs=self.runs,
            execution_config=execution_config,
            default_workspace=self.default_workspace,
            is_aborted=self.is_aborted,
            tool_policies=policies.scoped(lambda: self.active_controllers(run_id)),
            session_controls=self.runs.session_controls,
            session_controllers=self.session_controllers_for_run(run_id),
            agent_controls=self.host.agents,
            refresh_controls=resources.bind_controls,
        )
        resources.tool_calls = coordinator
        return coordinator

    def session_controllers_for_run(self, run_id: str) -> SessionControllerRegistry:
        snapshot = self.snapshot_for_run(run_id)
        return snapshot.session_controllers if snapshot is not None else SessionControllerRegistry()

    def request_providers_for_run(self, run_id: str) -> tuple[RequestProviders, Container[str]]:
        resources = self._resources.get(run_id)
        if resources is None:
            return self.registries.request_providers, ()
        snapshot = resources.snapshot
        providers = (
            snapshot.request_providers
            if snapshot is not None
            else self.registries.request_providers
        )
        return providers, resources.controller_ids

    async def _bind_model_decision(self, run: RunRecord, model_round: int) -> RunRecord:
        await self.refresh_skills()
        return await self.bind_decision(run, model_round)

    async def bind_decision(self, run: RunRecord, model_round: int) -> RunRecord:
        await self.host.synchronize()
        return await run_blocking(self._capture_decision, run=run, model_round=model_round)

    def _capture_decision(
        self,
        *,
        run: RunRecord,
        model_round: int,
    ) -> RunRecord:
        resources = self._resources[run.run_id]
        resources.bind_snapshot(
            self.host.catalog.snapshot() if self.host.catalog is not None else None,
            self.registries.tools,
            lambda: self.active_controllers(run.run_id),
        )
        with self.runs.store.session_mutation(run.session_id):
            latest = self.runs.store.load_run(run.session_id, run.run_id)
            session = self.runs.store.load_session_record(run.session_id)
            if latest.history_epoch != session.history_epoch:
                raise SessionCommitConflict("Run belongs to withdrawn Session history")
            if latest.abort_requested or latest.status not in ACTIVE_RUN_STATUSES:
                return latest
            snapshot = resources.snapshot
            require_available_controls(
                session.controls, snapshot.session_controllers if snapshot is not None else None
            )
            metadata = (
                latest.metadata_with_extension_binding(
                    snapshot.catalog_id, snapshot.generation_metadata
                )
                if latest.kind == "agent" and snapshot is not None
                else dict(latest.metadata)
            )
            metadata["session_control_snapshot"] = session.controls.run_snapshot(model_round)
            resources.controller_ids = frozenset(
                item.controller_id for item in session.controls.activations
            )
            update: dict[str, object] = {"metadata": metadata}
            if latest.kind == "agent" and snapshot is not None:
                update["continuation"] = continuation_checkpoint(latest, snapshot, session.controls)
            if (
                latest.kind == "agent"
                and session.session_kind == "primary"
                and self.host.agent_definitions is not None
            ):
                tool_permissions, plugin_permissions = self.permissions()
                catalog = self.host.agent_definitions.catalog_snapshot(
                    self.tools_for_run(latest.run_id),
                    permission_overrides=tool_permissions,
                    plugin_permission_overrides=plugin_permissions,
                    approval_mode=session.approval_mode,
                    spawn_policy=(
                        self.host.agents.spawn_policy if self.host.agents is not None else None
                    ),
                )
                update["agent_catalog"] = catalog
                if self.host.agents is not None:
                    resources.bind_agent_catalog(catalog)
            updated = latest.model_copy(update=update)
            self.runs.store.save_run(updated)
            return updated

    async def execute(
        self,
        *,
        session: SessionRecord,
        run: RunRecord,
        adapter: RuntimeAdapter,
        abort_signal: AbortSignal,
        on_provider_stream_start: Callable[[], None] | None = None,
        resuming_driver: bool = False,
    ) -> RunResult:
        extensions = self.host.catalog
        try:
            model_requests = RunModelRequests(
                adapter=adapter,
                tool_definitions=lambda: self.tools_for_run(run.run_id).definitions(),
                run_budget=self.delegation_budget(run.run_id) or self.root_budget_for_run(run),
                ports=self.model_ports,
                bind_decision=self._bind_model_decision,
                on_stream_start=on_provider_stream_start,
            )
            context = NativeRunDriverContext(
                session=session,
                run=run,
                abort_signal=abort_signal,
                request_model=model_requests.execute,
                request_tools=self.request_model_tools,
                request_driver_tools=self.request_driver_tools,
                runs=self.runs,
                workspace=session.workspace or self.default_workspace,
            )
            if run.driver.is_default:
                driver = InnerAgentLoop(lambda response_id: self.may_finish(context, response_id))
                scope = (
                    extensions.driver_scope(context) if extensions is not None else nullcontext()
                )
                with scope:
                    result = await context.invoke(driver, resuming=resuming_driver)
            else:
                if extensions is None:
                    raise ValueError("Run driver catalog is unavailable")
                async with extensions.bind_driver(run.driver) as binding:
                    result = await context.invoke(binding.value.handler, resuming=resuming_driver)
        except Exception as exc:  # noqa: BLE001 - settle Run driver initialization failures.
            result = await self.runs.fail(
                session=session,
                run=run,
                error=(
                    f"Run driver initialization failed: {type(exc).__name__}: "
                    f"{redact_text(str(exc))}"
                ),
                final_text="",
                had_tool_error=False,
            )
        return await self.runs.finalize_requested_abort(result)

    async def request_driver_tools(
        self, request: DriverToolBatchRequest
    ) -> ToolBatchHandlingResult:
        await self.refresh_configuration()
        run = await self.bind_decision(request.run, request.run.model_round_count)
        session = await run_blocking(self.runs.store.load_session_record, run.session_id)
        return await self.tool_calls_for_run(run.run_id).handle_driver_batch(
            session=session,
            run=run,
            tool_calls=request.calls,
            turn_id=request.turn_id,
            abort_signal=request.abort_signal,
            checkpoint=request.checkpoint,
        )

    async def request_model_tools(self, request: ModelToolBatchRequest) -> ToolBatchHandlingResult:
        await self.refresh_configuration()
        session = await run_blocking(self.runs.store.load_session_record, request.run.session_id)
        return await self.tool_calls_for_run(request.run.run_id).handle_model_batch(
            request, session
        )

    async def may_finish(self, context: NativeRunDriverContext, response_id: str) -> bool:
        response = context.model_response(response_id)
        try:
            completion = await self.evaluate_completion(
                session=context.session,
                run=context.run,
                assistant_text=response.text,
                assistant_reasoning=response.reasoning,
                turn_id=context.turn_id,
            )
        except Exception as exc:  # noqa: BLE001 - native turn policy boundary.
            await context.fail(f"turn policy evaluation failed: {exc}")
        if completion.failures:
            await context.pause("turn_policy_blocked")
        if completion.should_continue:
            context.final_text = ""
            return False
        return not await run_blocking(self.has_pending_steering, context.session_id)

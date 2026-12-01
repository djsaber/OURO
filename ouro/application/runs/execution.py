from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ouro.application.models.requests import ModelRequestPorts, RunModelRequests
from ouro.application.runs.drivers import NativeRunDriverContext
from ouro.application.runs.lifecycle import RunLifecycle
from ouro.application.runtime.resources import RunResources, continuation_checkpoint
from ouro.application.session_controls import require_available_controls
from ouro.core.adapter import RuntimeAdapter
from ouro.core.callbacks import run_blocking
from ouro.core.cancellation import AbortSignal
from ouro.core.inner_loop import InnerAgentLoop
from ouro.core.messages import MessageRecord
from ouro.core.redaction import redact_text
from ouro.core.results import RunResult
from ouro.core.run_budget import RunBudgetPolicy
from ouro.core.session_commits import SessionCommitConflict
from ouro.core.state import ACTIVE_RUN_STATUSES, RunRecord, SessionRecord
from ouro.core.tool_requests import (
    DriverToolBatchRequest,
    ModelToolBatchRequest,
    ToolBatchHandlingResult,
)
from ouro.core.tools import PermissionMode
from ouro.core.turn_policies import TurnPolicyEvaluation
from ouro.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from ouro.application.runtime.extensions import RuntimeCapabilities
    from ouro.application.runtime.resources import RuntimeHostBindings
    from ouro.application.tool_calls import ToolCallCoordinator


@dataclass
class RunDriverExecution:
    """Invoke a Driver with one Run's model stream, tool selection and recovery position."""

    runs: RunLifecycle
    host: RuntimeHostBindings
    model_ports: ModelRequestPorts
    host_tools: ToolRegistry
    refresh_skills: Callable[[], Awaitable[None]]
    permissions: Callable[[], tuple[Mapping[str, PermissionMode], Mapping[str, PermissionMode]]]
    budget_for_run: Callable[[RunRecord], RunBudgetPolicy]
    tool_calls_for_run: Callable[[str], ToolCallCoordinator]
    refresh_configuration: Callable[[], Awaitable[None]]
    consume_inputs: Callable[[RunRecord, str], Awaitable[list[MessageRecord]]]
    evaluate_completion: Callable[..., Awaitable[TurnPolicyEvaluation]]
    default_workspace: str | None
    resources: dict[str, RunResources] = field(default_factory=dict, init=False)

    def release_resources(self, run_id: str) -> None:
        resources = self.resources.pop(run_id, None)
        if resources is not None and (snapshot := resources.snapshot) is not None:
            del resources  # A failing close must not retain the Run through its traceback.
            snapshot.close()

    def snapshot_for_run(self, run_id: str | None) -> RuntimeCapabilities | None:
        resources = self.resources.get(run_id) if run_id is not None else None
        return resources.snapshot if resources is not None else None

    def active_controllers(self, run_id: str) -> set[str]:
        resources = self.resources.get(run_id)
        return set(resources.controller_ids) if resources is not None else set()

    def tools_for_run(self, run_id: str) -> ToolRegistry:
        def active_controller_ids() -> set[str]:
            return self.active_controllers(run_id)

        resources = self.resources.get(run_id)
        if resources is None:
            return self.host_tools.scoped(active_controller_ids)
        return resources.select_tools(self.host_tools, active_controller_ids)

    async def bind_decision(self, run: RunRecord, model_round: int) -> RunRecord:
        await self.refresh_skills()
        if self.host.catalog is not None:
            await self.host.catalog.synchronize()
        return await run_blocking(self._capture_decision, run=run, model_round=model_round)

    def _capture_decision(
        self,
        *,
        run: RunRecord,
        model_round: int,
    ) -> RunRecord:
        resources = self.resources[run.run_id]
        resources.bind_snapshot(
            self.host.catalog.snapshot() if self.host.catalog is not None else None,
            self.host_tools,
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
        resume_turn_id: str | None = None,
    ) -> RunResult:
        extensions = self.host.catalog
        try:
            model_requests = RunModelRequests(
                adapter=adapter,
                tool_definitions=lambda: self.tools_for_run(run.run_id).definitions(),
                run_budget=self.budget_for_run(run),
                ports=self.model_ports,
                bind_decision=self.bind_decision,
                on_stream_start=on_provider_stream_start,
            )
            context = NativeRunDriverContext(
                session=session,
                run=run,
                abort_signal=abort_signal,
                request_model=model_requests.execute,
                request_tools=self.request_model_tools,
                request_driver_tools=self.request_driver_tools,
                consume_inputs=self.consume_inputs,
                runs=self.runs,
                workspace=session.workspace or self.default_workspace,
                resume_turn_id=resume_turn_id,
            )
            if run.driver.is_default:
                driver = InnerAgentLoop(turns=NativeRunTurns(context, self.evaluate_completion))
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
        session = await run_blocking(
            self.runs.store.load_session_record, request.session.session_id
        )
        response = request.response
        return await self.tool_calls_for_run(request.run.run_id).handle_batch(
            session,
            request.run,
            list(response.tool_calls),
            turn_id=request.turn_id,
            assistant_text=response.text,
            assistant_reasoning=response.reasoning,
            assistant_model_response=response.model_response,
            assistant_continuation=response.continuation,
            abort_signal=request.abort_signal,
            driver_checkpoint=request.driver_checkpoint,
        )


class NativeRunTurns:
    """Default-loop turn semantics over the same native Driver execution state."""

    def __init__(
        self,
        context: NativeRunDriverContext,
        evaluate_completion: Callable[..., Awaitable[TurnPolicyEvaluation]],
    ) -> None:
        self.context = context
        self.evaluate_completion = evaluate_completion

    async def consume_inputs(self) -> bool:
        return bool(await self.context.consume_inputs())

    async def may_finish(self, response_id: str) -> bool:
        context = self.context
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
        return True

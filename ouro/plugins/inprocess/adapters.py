"""Adapt SDK execution and observation interfaces for the host."""

from __future__ import annotations

import asyncio

from ouro.core.callbacks import invoke_owned_callback
from ouro.core.cancellation import AbortSignal
from ouro.core.compaction import CompactionAbortedError, CompactionArtifact, CompactionRequest
from ouro.core.context_providers import (
    ContextFragment,
    ContextProviderCall,
    ContextProviderRegistration,
    ContextProviderResult,
)
from ouro.core.observers import (
    ContextPreparedObservation,
    Observation,
    ObserverRegistration,
    RunFinishedObservation,
    RuntimeEventObservation,
    ToolCallFinishedObservation,
    ToolCallRequestedObservation,
)
from ouro.core.session_controls import (
    SessionInputBatchRequest,
    SessionInputRequest,
)
from ouro.core.system_prompts import SystemPromptFragment, SystemPromptRegistration
from ouro.plugins.contributions.models import CommandBinding
from ouro.plugins.harness_calls import bind_context_callback, invoke_plugin_callback
from ouro.plugins.inprocess.callback_inputs import sdk_value
from ouro.plugins.inprocess.session_controls import from_sdk_control_transitions
from ouro.plugins.invocation import plugin_invocation
from ouro.plugins.registry import PluginCommand, PluginCommandRequest, PluginCommandResult
from ouro.sdk.plugins import v8 as sdk


def adapt_observer(
    contribution: sdk.ObserverContribution, *, owner_id: str
) -> ObserverRegistration:
    async def handler(observation: Observation) -> None:
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            _sdk_observation(observation),
            snapshot=observation.harness,
            owner_id=owner_id,
            writable=False,
        )
        if raw is not None:
            raise TypeError("observer handler must return None")

    return ObserverRegistration(
        plugin_id="",
        observer_id=contribution.id,
        event=contribution.event,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        event_types=tuple(contribution.event_types),
        active_when_controller_id=contribution.active_when,
    )


def _sdk_observation(observation: Observation) -> sdk.Observation:
    if isinstance(observation, RuntimeEventObservation):
        return sdk_value(
            sdk.RuntimeEventObservation,
            observation,
            record=sdk_value(sdk.RuntimeEventView, observation.record),
        )
    if isinstance(observation, ContextPreparedObservation):
        return sdk_value(sdk.ContextPreparedObservation, observation)
    if isinstance(observation, ToolCallRequestedObservation):
        return sdk_value(sdk.ToolCallRequestedObservation, observation)
    if isinstance(observation, ToolCallFinishedObservation):
        return sdk_value(sdk.ToolCallFinishedObservation, observation)
    if isinstance(observation, RunFinishedObservation):
        outcome = observation.outcome
        return sdk_value(
            sdk.RunFinishedObservation,
            observation,
            outcome=sdk.RunOutcome(
                session_id=outcome.session_id,
                run_id=outcome.run_id,
                status=outcome.status,
                origin=outcome.origin,
                final_text=outcome.final_text,
                error=outcome.error,
                usage=outcome.usage,
            ),
        )
    raise TypeError(f"unsupported observation: {type(observation).__name__}")


def adapt_command(
    contribution: sdk.CommandContribution | CommandBinding, *, owner_id: str
) -> PluginCommand:
    async def handler(request: PluginCommandRequest) -> PluginCommandResult:
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            sdk_value(sdk.CommandCall, request),
            snapshot=request.harness,
            owner_id=owner_id,
            writable=True,
        )
        if isinstance(raw, str):
            return PluginCommandResult(
                command_id=request.command_id, output=raw, harness_change=change
            )
        if isinstance(raw, sdk.CommandOutput):
            return PluginCommandResult(
                harness_change=change,
                command_id=request.command_id,
                output=raw.output,
                run_action=raw.run_action,
                data=dict(raw.data),
                session_inputs=[
                    SessionInputRequest.model_validate(item, from_attributes=True)
                    for item in raw.session_inputs
                ],
                session_input_batches=[
                    SessionInputBatchRequest.model_validate(batch, from_attributes=True)
                    for batch in raw.session_input_batches
                ],
                session_control_transitions=from_sdk_control_transitions(
                    raw.session_control_transitions
                ),
            )
        return PluginCommandResult(
            command_id=request.command_id, data=dict(raw), harness_change=change
        )

    return PluginCommand(
        name=contribution.id,
        handler=handler,
        timeout_seconds=contribution.timeout_seconds,
    )


def adapt_context(
    contribution: sdk.ContextContribution, *, owner_id: str
) -> ContextProviderRegistration:
    async def handler(call: ContextProviderCall) -> ContextProviderResult:
        raw, change = await invoke_plugin_callback(
            contribution.handler,
            sdk.ContextCall(
                session_id=call.session_id,
                run_id=call.run_id,
                message_count=call.message_count,
                model_round=call.model_round,
                workspace=call.workspace,
            ),
            snapshot=call.harness,
            owner_id=owner_id,
            writable=False,
        )
        if isinstance(raw, sdk.ContextOutput):
            values = raw.fragments
        elif isinstance(raw, str):
            values = (raw,)
        else:
            values = raw
        return ContextProviderResult(
            fragments=[
                ContextFragment(
                    text=value.text,
                    revision=value.revision,
                    role=value.role,
                    semantic_tag=value.semantic_tag,
                )
                if isinstance(value, sdk.ContextFragment)
                else ContextFragment(text=value)
                for value in values
                if value
            ]
        )

    return ContextProviderRegistration(
        plugin_id="",
        provider_id=contribution.id,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        failure_mode=contribution.failure_mode,
        active_when_controller_id=contribution.active_when,
    )


def adapt_system_prompt(
    contribution: sdk.SystemPromptContribution, *, owner_id: str
) -> SystemPromptRegistration:
    async def handler(workspace: str | None) -> SystemPromptFragment:
        with plugin_invocation(
            owner_id, writable=False, workspace=workspace, inherit_run_ports=False
        ) as invocation:
            fragment = await invoke_owned_callback(
                contribution.handler,
                sdk.SystemPromptCall(workspace=workspace),
                on_cancel=invocation.close,
            )
        if not isinstance(fragment, sdk.SystemPromptFragment):
            raise TypeError("system prompt provider must return SystemPromptFragment")
        return SystemPromptFragment(text=fragment.text, semantic_tag=fragment.semantic_tag)

    return SystemPromptRegistration(
        plugin_id="",
        provider_id=contribution.id,
        handler=handler,
        priority=contribution.priority,
        timeout_seconds=contribution.timeout_seconds,
        failure_mode=contribution.failure_mode,
        active_when_controller_id=contribution.active_when,
    )


class SDKCompactionStrategy:
    def __init__(self, contribution: sdk.CompactionContribution, *, owner_id: str) -> None:
        self._owner_id = owner_id
        self.strategy_id = contribution.id
        self.version = contribution.version
        self._handler = bind_context_callback(contribution.handler)

    async def compact(
        self,
        request: CompactionRequest,
        *,
        signal: AbortSignal | None = None,
    ) -> CompactionArtifact:
        context = _SDKCompactionCancellationContext(signal)
        context.raise_if_aborted()
        call = sdk.CompactionCall(
            session_id=request.session_id,
            run_id=request.run_id,
            agent_system_prompt=request.agent_system_prompt,
            previous_summary=request.previous_summary,
            messages=tuple(
                message.model_dump(mode="json", exclude_none=True) for message in request.messages
            ),
        )
        raw, _ = await invoke_plugin_callback(
            self._handler,
            call,
            snapshot=request.harness,
            owner_id=self._owner_id,
            writable=False,
            signal=signal,
            context=context,
        )
        context.raise_if_aborted()
        return CompactionArtifact(summary=raw.summary, usage=dict(raw.usage))


class _SDKCompactionCancellationContext:
    def __init__(self, signal: AbortSignal | None, *, poll_interval: float = 0.05) -> None:
        self._signal = signal
        self._poll_interval = poll_interval

    @property
    def is_aborted(self) -> bool:
        return self._signal.is_aborted() if self._signal is not None else False

    @property
    def abort_reason(self) -> str:
        return self._signal.reason if self._signal is not None else "Compaction aborted"

    def raise_if_aborted(self) -> None:
        if self.is_aborted:
            raise CompactionAbortedError(self.abort_reason)

    async def sleep(self, seconds: float) -> None:
        deadline = asyncio.get_running_loop().time() + seconds
        while True:
            self.raise_if_aborted()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(self._poll_interval, remaining))


class SDKBackgroundService:
    def __init__(self, contribution: sdk.BackgroundServiceContribution, *, owner_id: str) -> None:
        del owner_id
        self.service_id = contribution.id
        self._start = contribution.start
        self._stop = contribution.stop

    async def start(self) -> None:
        await invoke_owned_callback(self._start)

    async def stop(self) -> None:
        await invoke_owned_callback(self._stop)

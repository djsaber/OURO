"""Catalog wrappers that bind contributions to their generation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, Self

from ouro.core.callbacks import invoke_owned_callback
from ouro.core.compaction import CompactionArtifact, CompactionRequest, CompactionStrategy
from ouro.core.observers import Observation, ObserverRegistration
from ouro.core.run_drivers import (
    DriverFinished,
    DriverResume,
    DriverSuspended,
    RunDriverContext,
    RunDriverRegistration,
)
from ouro.core.session_controller_registry import SessionController
from ouro.plugins.catalog.gates import GenerationGate
from ouro.plugins.providers import ProviderRegistration
from ouro.sdk.plugins import providers as provider_sdk
from ouro.tools import Tool, ToolExecutionContext
from ouro.tools.base import ToolExecutionResult


def gate_provider(registration: ProviderRegistration, gate: GenerationGate) -> ProviderRegistration:
    async def stream(
        request: provider_sdk.ProviderRequest, output: provider_sdk.ProviderOutput
    ) -> None:
        async with gate.invocation():
            await registration.stream(request, output)

    async def check(request: provider_sdk.ProviderRequest) -> provider_sdk.ProviderCheck:
        async with gate.invocation():
            return await registration.check(request)

    return replace(registration, stream=stream, check=check)


def _gated_callback[Call, Result](
    handler: Callable[[Call], Result | Awaitable[Result]], gate: GenerationGate
) -> Callable[[Call], Awaitable[Result]]:
    async def invoke(call: Call) -> Result:
        async with gate.invocation():
            return await invoke_owned_callback(handler, call)

    return invoke


def gate_session_controller(
    controller: SessionController, gate: GenerationGate
) -> SessionController:
    return replace(
        controller,
        activate_handler=_gated_callback(controller.activate_handler, gate),
        deactivate_handler=_gated_callback(controller.deactivate_handler, gate),
    )


def gate_tool(tool: Tool, gate: GenerationGate) -> Tool:
    async def invoke(
        invocation,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        async with gate.invocation():
            return await tool.execute(invocation, context=context)

    async def resume(
        invocation,
        resolution,
        request,
        context: ToolExecutionContext,
    ):
        async with gate.invocation():
            return await tool.resume(
                invocation,
                resolution,
                request=request,
                context=context,
            )

    return Tool(
        definition=tool.definition,
        handler=invoke,
        resume_handler=resume if tool.resume_handler is not None else None,
    )


def gate_observer(
    registration: ObserverRegistration,
    gate: GenerationGate,
) -> ObserverRegistration:
    async def invoke(observation: Observation) -> None:
        async with gate.invocation():
            result = await invoke_owned_callback(registration.handler, observation)
            if result is not None:
                raise TypeError("observer handler must return None")

    return replace(registration, handler=invoke)


class _HandlerRegistration[Call, Result](Protocol):
    @property
    def handler(self) -> Callable[[Call], Result | Awaitable[Result]]: ...

    def __replace__(self, *, handler: Callable[[Call], Awaitable[Result]]) -> Self: ...


def gate_handler[R: _HandlerRegistration[Any, Any]](registration: R, gate: GenerationGate) -> R:
    return registration.__replace__(handler=_gated_callback(registration.handler, gate))


@dataclass
class GatedCompactionStrategy:
    delegate: CompactionStrategy
    gate: GenerationGate
    strategy_id: str = field(init=False)
    version: str = field(init=False)

    def __post_init__(self) -> None:
        self.strategy_id = self.delegate.strategy_id
        self.version = self.delegate.version

    async def compact(
        self,
        request: CompactionRequest,
        *,
        signal=None,
    ) -> CompactionArtifact:
        async with self.gate.invocation():
            return await self.delegate.compact(request, signal=signal)


def gate_driver(registration: RunDriverRegistration, gate: GenerationGate) -> RunDriverRegistration:
    async def invoke(
        context: RunDriverContext, resume: DriverResume | None
    ) -> DriverFinished | DriverSuspended:
        async with gate.invocation():
            return await registration.handler(context, resume)

    return replace(registration, handler=invoke)

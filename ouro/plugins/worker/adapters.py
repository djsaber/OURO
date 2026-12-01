"""Adapt worker contributions to host execution interfaces."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ouro.plugins.contributions.models import CommandBinding
from ouro.plugins.worker.codec import _worker_schema
from ouro.sdk.plugins import v7 as sdk

if TYPE_CHECKING:
    from ouro.plugins.worker.instance import WorkerPluginInstance


WorkerContributionBuilder = Callable[
    ["WorkerPluginInstance", object, dict[str, set[str]]],
    list[Any],
]


def worker_tools(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    return [
        sdk.ToolContribution(
            id=item.id,
            exposed_name=item.exposed_name,
            description=item.description,
            permission_mode=item.permission_mode,
            permission_control=item.permission_control,
            effect=item.effect,
            batch_behavior=item.batch_behavior,
            parameters_schema=_worker_schema(raw, "tools", item.id, "parameters_schema"),
            result_schema=_worker_schema(raw, "tools", item.id, "result_schema"),
            handler=instance._tool_handler(item.id),
            resume_handler=(instance._tool_resume_handler(item.id) if item.resumable else None),
            supports_unattended=item.supports_unattended,
            active_when=item.active_when,
            interaction_controller=item.interaction_controller,
        )
        for item in instance.manifest.contributes.tools
        if item.id in available.get("tools", set())
    ]


def worker_observers(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.ObserverContribution(
            id=item.id,
            event=item.event,
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            event_types=tuple(item.event_types),
            active_when=item.active_when,
            handler=instance._observer_handler(item.id),
        )
        for item in instance.manifest.contributes.observers
        if item.id in available.get("observers", set())
    ]


def worker_commands(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        CommandBinding(id=item.id, handler=instance._command_handler(item.id))
        for item in instance.manifest.contributes.commands
        if item.id in available.get("commands", set())
    ]


def worker_session_controllers(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.SessionControllerContribution(
            id=item.id,
            description=item.description,
            claims=tuple(
                sdk.SessionControlClaim(domain=claim.domain, access=claim.access)
                for claim in item.claims
            ),
            activate=instance._session_controller_handler(item.id),
            deactivate=instance._session_controller_handler(item.id),
            timeout_seconds=item.timeout_seconds,
        )
        for item in instance.manifest.contributes.session_controllers
        if item.id in available.get("session_controllers", set())
    ]


def worker_context_providers(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.ContextContribution(
            id=item.id,
            handler=instance._context_handler(item.id),
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            failure_mode=item.failure_mode,
            active_when=item.active_when,
        )
        for item in instance.manifest.contributes.context_providers
        if item.id in available.get("context_providers", set())
    ]


def worker_system_prompts(
    instance: WorkerPluginInstance, raw: object, available: dict[str, set[str]]
) -> list[sdk.SystemPromptContribution]:
    del raw
    return [
        sdk.SystemPromptContribution(
            id=item.id,
            handler=instance._system_prompt_handler(item.id),
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            failure_mode=item.failure_mode,
            active_when=item.active_when,
        )
        for item in instance.manifest.contributes.system_prompt_providers
        if item.id in available.get("system_prompt_providers", set())
    ]


def worker_compaction_strategies(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.CompactionContribution(
            id=item.id,
            version="1",
            handler=instance._compaction_handler(item.id),
        )
        for item in instance.manifest.contributes.compaction_strategies
        if item.id in available.get("compaction_strategies", set())
    ]


def worker_background_services(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.BackgroundServiceContribution(
            id=item.id,
            start=instance._background_handler(item.id, start=True),
            stop=instance._background_handler(item.id, start=False),
        )
        for item in instance.manifest.contributes.background_services
        if item.id in available.get("background_services", set())
    ]


def worker_continuation_policies(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.ContinuationPolicyContribution(
            id=item.id,
            handler=instance._continuation_handler(item.id),
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            active_when=item.active_when,
        )
        for item in instance.manifest.contributes.continuation_policies
        if item.id in available.get("continuation_policies", set())
    ]


def worker_tool_policies(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.ToolPolicyContribution(
            id=item.id,
            handler=instance._tool_policy_handler(item.id),
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            active_when=item.active_when,
        )
        for item in instance.manifest.contributes.tool_policies
        if item.id in available.get("tool_policies", set())
    ]


def worker_prompt_policies(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.PromptPolicyContribution(
            id=item.id,
            handler=instance._prompt_policy_handler(item.id),
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            active_when=item.active_when,
        )
        for item in instance.manifest.contributes.prompt_policies
        if item.id in available.get("prompt_policies", set())
    ]


def worker_turn_policies(
    instance: WorkerPluginInstance,
    raw: object,
    available: dict[str, set[str]],
) -> list[Any]:
    del raw
    return [
        sdk.TurnPolicyContribution(
            id=item.id,
            handler=instance._turn_policy_handler(item.id),
            priority=item.priority,
            timeout_seconds=item.timeout_seconds,
            active_when=item.active_when,
        )
        for item in instance.manifest.contributes.turn_policies
        if item.id in available.get("turn_policies", set())
    ]


def worker_run_drivers(
    instance: WorkerPluginInstance, raw: object, available: dict[str, set[str]]
) -> list[Any]:
    return [
        sdk.RunDriverContribution(item.id, instance.driver_bridge.handler(item.id))
        for item in instance.manifest.contributes.run_drivers
        if item.id in available.get("run_drivers", set())
    ]


def worker_providers(
    instance: WorkerPluginInstance, raw: object, available: dict[str, set[str]]
) -> list[Any]:
    return [
        instance.provider_bridge.contribution(item.id)
        for item in instance.manifest.contributes.providers
        if item.id in available.get("providers", set())
    ]

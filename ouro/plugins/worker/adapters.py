"""Adapt worker contributions to host execution interfaces."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ouro.plugins.contributions.models import CommandBinding
from ouro.sdk.plugins import v7 as sdk

if TYPE_CHECKING:
    from ouro.plugins import manifest
    from ouro.plugins.worker.instance import WorkerPluginInstance


type WorkerContributionBuilder = Callable[[WorkerPluginInstance, Any, dict[str, Any]], object]


def tool(
    instance: WorkerPluginInstance, item: manifest.ToolContributionSpec, descriptor: dict[str, Any]
) -> sdk.ToolContribution:
    return sdk.ToolContribution(
        id=item.id,
        exposed_name=item.exposed_name,
        description=item.description,
        permission_mode=item.permission_mode,
        permission_control=item.permission_control,
        effect=item.effect,
        batch_behavior=item.batch_behavior,
        parameters_schema=dict(descriptor.get("parameters_schema", {})),
        result_schema=dict(descriptor.get("result_schema", {})),
        handler=instance._tool_handler(item.id),
        resume_handler=(instance._tool_resume_handler(item.id) if item.resumable else None),
        supports_unattended=item.supports_unattended,
        active_when=item.active_when,
        interaction_controller=item.interaction_controller,
    )


def observer(
    instance: WorkerPluginInstance,
    item: manifest.ObserverContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.ObserverContribution:
    return sdk.ObserverContribution(
        id=item.id,
        event=item.event,
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        event_types=tuple(item.event_types),
        active_when=item.active_when,
        handler=instance._observer_handler(item.id),
    )


def command(
    instance: WorkerPluginInstance,
    item: manifest.CommandContributionSpec,
    _descriptor: dict[str, Any],
) -> CommandBinding:
    return CommandBinding(id=item.id, handler=instance._command_handler(item.id))


def session_controller(
    instance: WorkerPluginInstance,
    item: manifest.SessionControllerContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.SessionControllerContribution:
    return sdk.SessionControllerContribution(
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


def context_provider(
    instance: WorkerPluginInstance, item: manifest.RequestProviderSpec, _descriptor: dict[str, Any]
) -> sdk.ContextContribution:
    return sdk.ContextContribution(
        id=item.id,
        handler=instance._context_handler(item.id),
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        failure_mode=item.failure_mode,
        active_when=item.active_when,
    )


def system_prompt(
    instance: WorkerPluginInstance, item: manifest.RequestProviderSpec, _descriptor: dict[str, Any]
) -> sdk.SystemPromptContribution:
    return sdk.SystemPromptContribution(
        id=item.id,
        handler=instance._system_prompt_handler(item.id),
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        failure_mode=item.failure_mode,
        active_when=item.active_when,
    )


def compaction_strategy(
    instance: WorkerPluginInstance,
    item: manifest.NamedContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.CompactionContribution:
    return sdk.CompactionContribution(
        id=item.id,
        version="1",
        handler=instance._compaction_handler(item.id),
    )


def background_service(
    instance: WorkerPluginInstance,
    item: manifest.BackgroundServiceContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.BackgroundServiceContribution:
    return sdk.BackgroundServiceContribution(
        id=item.id,
        start=instance._background_handler(item.id, start=True),
        stop=instance._background_handler(item.id, start=False),
    )


def continuation_policy(
    instance: WorkerPluginInstance,
    item: manifest.ContinuationPolicyContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.ContinuationPolicyContribution:
    return sdk.ContinuationPolicyContribution(
        id=item.id,
        handler=instance._continuation_handler(item.id),
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        active_when=item.active_when,
    )


def tool_policy(
    instance: WorkerPluginInstance,
    item: manifest.ToolPolicyContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.ToolPolicyContribution:
    return sdk.ToolPolicyContribution(
        id=item.id,
        handler=instance._tool_policy_handler(item.id),
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        active_when=item.active_when,
    )


def prompt_policy(
    instance: WorkerPluginInstance,
    item: manifest.PromptPolicyContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.PromptPolicyContribution:
    return sdk.PromptPolicyContribution(
        id=item.id,
        handler=instance._prompt_policy_handler(item.id),
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        active_when=item.active_when,
    )


def turn_policy(
    instance: WorkerPluginInstance,
    item: manifest.TurnPolicyContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.TurnPolicyContribution:
    return sdk.TurnPolicyContribution(
        id=item.id,
        handler=instance._turn_policy_handler(item.id),
        priority=item.priority,
        timeout_seconds=item.timeout_seconds,
        active_when=item.active_when,
    )


def run_driver(
    instance: WorkerPluginInstance,
    item: manifest.NamedContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.RunDriverContribution:
    return sdk.RunDriverContribution(item.id, instance.driver_bridge.handler(item.id))


def provider(
    instance: WorkerPluginInstance,
    item: manifest.NamedContributionSpec,
    _descriptor: dict[str, Any],
) -> sdk.ProviderContribution:
    return instance.provider_bridge.contribution(item.id)

"""Validate and bind contribution records without owning lifecycle or catalogs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Literal

from ouro.core.cancellation import AbortSignal
from ouro.core.compaction import CompactionArtifact, CompactionRequest, CompactionStrategy
from ouro.core.continuations import ContinuationPolicyRegistration
from ouro.core.observers import ObserverRegistration
from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.core.prompt_policies import PromptPolicyRegistration
from ouro.core.request_providers import RequestProviderRegistration
from ouro.core.run_drivers import RunDriverRegistration
from ouro.core.session_controller_registry import SessionController
from ouro.core.tool_policies import ToolPolicyRegistration
from ouro.core.turn_policies import TurnPolicyRegistration
from ouro.plugins.contributions.models import (
    ContributionOwner,
    ContributionValidationError,
    PluginContributions,
    PreparedBackgroundService,
)
from ouro.plugins.manifest import (
    PluginManifest,
    ToolContributionSpec,
)
from ouro.plugins.providers import ProviderRegistration
from ouro.plugins.registry import PluginCommand, PluginCommandArgument
from ouro.tools.base import Tool


@dataclass(frozen=True)
class PreparationContext:
    manifest: PluginManifest
    contributions: PluginContributions
    owner: ContributionOwner
    resource_skills: tuple[PluginSkillPackage, ...]
    discovered_tools: tuple[Tool, ...]


@dataclass
class _BoundCompactionStrategy:
    strategy_id: str
    version: str
    delegate: CompactionStrategy

    async def compact(
        self,
        request: CompactionRequest,
        *,
        signal: AbortSignal | None = None,
    ) -> CompactionArtifact:
        return await self.delegate.compact(request, signal=signal)


def _unique_contribution_map[ContributionT](
    kind: str,
    values: Iterable[tuple[str, ContributionT]],
) -> dict[str, ContributionT]:
    indexed: dict[str, ContributionT] = {}
    for identity, value in values:
        if identity in indexed:
            raise ContributionValidationError(f"duplicate {kind} contribution: {identity}")
        indexed[identity] = value
    return indexed


def _allows_session_inputs(manifest: PluginManifest) -> bool:
    permissions = {request.id for request in manifest.permissions}
    return {"sessions.write", "background.run"}.issubset(permissions)


def _validate_declared_set(
    kind: str,
    declarations: Mapping[str, object],
    actual: Mapping[str, object],
) -> None:
    extra = sorted(set(actual) - set(declarations))
    missing = sorted(
        identity
        for identity, declaration in declarations.items()
        if identity not in actual and not bool(getattr(declaration, "optional", False))
    )
    if extra:
        raise ContributionValidationError(
            f"{kind} contributions are not declared in manifest: {', '.join(extra)}"
        )
    if missing:
        raise ContributionValidationError(
            f"required {kind} contributions are missing: {', '.join(missing)}"
        )


def _canonical_controller_id(plugin_id: str, controller_id: str | None) -> str | None:
    if controller_id is None:
        return None
    return f"{plugin_id}/session_controllers/{controller_id}"


def prepare_tools(
    manifest: PluginManifest,
    owner: ContributionOwner,
    tools: list[Tool],
    *,
    declarations: list[ToolContributionSpec] | None = None,
) -> tuple[Tool, ...]:
    declared = {
        item.exposed_name: item
        for item in (manifest.contributes.tools if declarations is None else declarations)
    }
    actual = _unique_contribution_map(
        "tool",
        ((tool.definition.name, tool) for tool in tools),
    )
    _validate_declared_set("tool", declared, actual)
    prepared: list[Tool] = []
    for name, tool in actual.items():
        declaration = declared[name]
        sdk_identity = tool.definition.metadata.get("sdk_contribution_id")
        if sdk_identity is not None and sdk_identity != declaration.id:
            raise ContributionValidationError(
                f"tool contribution id does not match manifest: {sdk_identity} != {declaration.id}"
            )
        if sdk_identity is not None and (
            tool.definition.permission_mode != declaration.permission_mode
            or tool.definition.permission_control != declaration.permission_control
            or tool.definition.effect != declaration.effect
            or tool.definition.batch_behavior != declaration.batch_behavior
            or tool.definition.resumable != declaration.resumable
            or tool.definition.supports_unattended != declaration.supports_unattended
            or tool.definition.active_when_controller_id != declaration.active_when
            or tool.definition.interaction_controller_id != declaration.interaction_controller
        ):
            raise ContributionValidationError(
                f"tool contract does not match manifest: {declaration.exposed_name}"
            )
        definition = tool.definition.model_copy(
            deep=True,
            update={
                "name": declaration.exposed_name,
                "canonical_id": f"{manifest.plugin_id}/tools/{declaration.id}",
                "description": declaration.description,
                "source": "builtin_plugin" if owner.plugin_class == "builtin" else "user_plugin",
                "permission_mode": declaration.permission_mode,
                "permission_control": declaration.permission_control,
                "effect": declaration.effect,
                "batch_behavior": declaration.batch_behavior,
                "resumable": declaration.resumable,
                "supports_unattended": declaration.supports_unattended,
                "active_when_controller_id": _canonical_controller_id(
                    manifest.plugin_id,
                    declaration.active_when,
                ),
                "interaction_controller_id": _canonical_controller_id(
                    manifest.plugin_id,
                    declaration.interaction_controller,
                ),
                "metadata": {
                    **tool.definition.metadata,
                    "plugin_id": manifest.plugin_id,
                    "plugin_version": manifest.version,
                    "plugin_class": owner.plugin_class,
                    "release_id": owner.release_id,
                    "package_digest": owner.package_digest,
                    "generation_id": owner.generation_id,
                    "contribution_id": declaration.id,
                },
            },
        )
        prepared.append(
            Tool(
                definition=definition,
                handler=tool.handler,
                resume_handler=tool.resume_handler,
            )
        )
    return tuple(prepared)


def commands(context: PreparationContext) -> tuple[PluginCommand, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in manifest.contributes.commands}
    actual = _unique_contribution_map(
        "command",
        ((command.name, command) for command in context.contributions.commands),
    )
    _validate_declared_set("command", declarations, actual)
    return tuple(
        replace(
            command,
            plugin_id=manifest.plugin_id,
            timeout_seconds=min(command.timeout_seconds, 5.0),
            generation_id=context.owner.generation_id,
            allow_session_inputs=_allows_session_inputs(manifest),
            description=declarations[command_id].description,
            usage=declarations[command_id].usage,
            argument_options=tuple(
                PluginCommandArgument(
                    value=item.value,
                    description=item.description,
                    usage=item.usage,
                )
                for item in declarations[command_id].argument_options
            ),
            requires_session=declarations[command_id].requires_session,
        )
        for command_id, command in actual.items()
    )


def session_controllers(context: PreparationContext) -> tuple[SessionController, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in manifest.contributes.session_controllers}
    actual = _unique_contribution_map(
        "session controller",
        (
            (controller.controller_id, controller)
            for controller in context.contributions.session_controllers
        ),
    )
    _validate_declared_set("session controller", declarations, actual)
    prepared: list[SessionController] = []
    for controller_id, controller in actual.items():
        declaration = declarations[controller_id]
        declared_claims = tuple((claim.domain, claim.access) for claim in declaration.claims)
        actual_claims = tuple((claim.domain, claim.access) for claim in controller.claims)
        if actual_claims != declared_claims:
            raise ContributionValidationError(
                f"session controller claims do not match manifest: {controller_id}"
            )
        prepared.append(
            replace(
                controller,
                description=declaration.description,
                timeout_seconds=min(declaration.timeout_seconds, 5.0),
                plugin_id=manifest.plugin_id,
                plugin_class=context.owner.plugin_class,
                release_id=context.owner.release_id,
                package_digest=context.owner.package_digest,
                generation_id=context.owner.generation_id,
                execution_contract_hash=None,
            )
        )
    return tuple(prepared)


def _prepare_discovered_tools(
    manifest: PluginManifest,
    owner: ContributionOwner,
    tools: tuple[Tool, ...],
) -> tuple[Tool, ...]:
    prepared: list[Tool] = []
    for tool in tools:
        remote_name = str(tool.definition.metadata.get("mcp_tool_name", ""))
        server_id = str(tool.definition.metadata.get("mcp_server_id", ""))
        if not remote_name or not server_id:
            raise ContributionValidationError(
                "dynamically discovered tools must carry MCP identity metadata"
            )
        definition = tool.definition.model_copy(
            update={
                "canonical_id": f"{manifest.plugin_id}/tools/mcp:{server_id}:{remote_name}",
                "permission_mode": "approval",
                "metadata": {
                    **tool.definition.metadata,
                    "plugin_id": manifest.plugin_id,
                    "plugin_version": manifest.version,
                    "plugin_class": owner.plugin_class,
                    "release_id": owner.release_id,
                    "package_digest": owner.package_digest,
                    "generation_id": owner.generation_id,
                    "contribution_id": f"mcp:{server_id}:{remote_name}",
                },
            }
        )
        prepared.append(
            Tool(
                definition=definition,
                handler=tool.handler,
                resume_handler=tool.resume_handler,
            )
        )
    return tuple(prepared)


def observers(context: PreparationContext) -> tuple[ObserverRegistration, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in manifest.contributes.observers}
    actual = _unique_contribution_map(
        "observer",
        ((observer.observer_id, observer) for observer in context.contributions.observers),
    )
    _validate_declared_set("observer", declarations, actual)
    prepared: list[ObserverRegistration] = []
    for observer_id, observer in actual.items():
        declaration = declarations[observer_id]
        if observer.event != declaration.event:
            raise ContributionValidationError(
                f"observer event does not match manifest: {observer_id}"
            )
        if tuple(observer.event_types) != tuple(declaration.event_types):
            raise ContributionValidationError(
                f"observer event_types do not match manifest: {observer_id}"
            )
        prepared.append(
            replace(
                observer,
                plugin_id=manifest.plugin_id,
                priority=declaration.priority,
                timeout_seconds=declaration.timeout_seconds,
                observer_id=observer_id,
                owner=context.owner.key,
                generation_id=context.owner.generation_id,
                active_when_controller_id=_canonical_controller_id(
                    manifest.plugin_id,
                    declaration.active_when,
                ),
            )
        )
    return tuple(prepared)


def compaction(context: PreparationContext) -> tuple[CompactionStrategy, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in manifest.contributes.compaction_strategies}
    actual: dict[str, CompactionStrategy] = {}
    for strategy in context.contributions.compaction_strategies:
        if strategy.strategy_id.startswith("builtin."):
            raise ContributionValidationError(
                f"plugin compaction strategy cannot use reserved id: {strategy.strategy_id}"
            )
        local_id = strategy.strategy_id
        prefix = f"{manifest.plugin_id}."
        if local_id.startswith(prefix):
            local_id = local_id[len(prefix) :]
        if local_id in actual:
            raise ContributionValidationError(
                f"duplicate compaction strategy contribution: {local_id}"
            )
        actual[local_id] = strategy
    _validate_declared_set("compaction strategy", declarations, actual)
    return tuple(
        _BoundCompactionStrategy(
            strategy_id=f"{manifest.plugin_id}.{local_id}",
            version=strategy.version,
            delegate=strategy,
        )
        for local_id, strategy in actual.items()
    )


type PolicyRegistration = (
    ContinuationPolicyRegistration
    | PromptPolicyRegistration
    | ToolPolicyRegistration
    | TurnPolicyRegistration
)


def policies(
    family: Literal["continuation", "prompt", "tool", "turn"], context: PreparationContext
) -> tuple[PolicyRegistration, ...]:
    manifest = context.manifest
    kind = f"{family}_policies"
    label = f"{family} policy"
    declarations = {item.id: item for item in getattr(manifest.contributes, kind)}
    actual: dict[str, PolicyRegistration] = _unique_contribution_map(
        label, ((item.policy_id, item) for item in getattr(context.contributions, kind))
    )
    _validate_declared_set(label, declarations, actual)
    if actual and family == "continuation" and not _allows_session_inputs(manifest):
        raise ContributionValidationError(
            "continuation policies require sessions.write and background.run permissions"
        )
    if (
        actual
        and family == "prompt"
        and not any(request.id == "sessions.prompt.inspect" for request in manifest.permissions)
    ):
        raise ContributionValidationError(
            "prompt policies require sessions.prompt.inspect permission"
        )
    registrations = []
    for identity, policy in actual.items():
        declaration = declarations[identity]
        registrations.append(
            replace(
                policy,
                plugin_id=manifest.plugin_id,
                priority=declaration.priority,
                timeout_seconds=declaration.timeout_seconds,
                owner=context.owner.key,
                generation_id=context.owner.generation_id,
                active_when_controller_id=_canonical_controller_id(
                    manifest.plugin_id, declaration.active_when
                ),
            )
        )
    return tuple(registrations)


def request_providers(
    kind: Literal["system_prompt_providers", "context_providers"], context: PreparationContext
) -> tuple[RequestProviderRegistration, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in getattr(manifest.contributes, kind)}
    actual = _unique_contribution_map(
        kind, ((item.provider_id, item) for item in getattr(context.contributions, kind))
    )
    _validate_declared_set(kind, declarations, actual)
    registrations = []
    for identity, provider in actual.items():
        declaration = declarations[identity]
        registrations.append(
            replace(
                provider,
                plugin_id=manifest.plugin_id,
                priority=declaration.priority,
                timeout_seconds=declaration.timeout_seconds,
                failure_mode=declaration.failure_mode,
                owner=context.owner.key,
                generation_id=context.owner.generation_id,
                active_when_controller_id=_canonical_controller_id(
                    manifest.plugin_id, declaration.active_when
                ),
            )
        )
    return tuple(registrations)


def tools(context: PreparationContext) -> tuple[Tool, ...]:
    registered = prepare_tools(context.manifest, context.owner, context.contributions.tools)
    discovered = _prepare_discovered_tools(
        context.manifest, context.owner, context.discovered_tools
    )
    return (*registered, *discovered)


def background_services(context: PreparationContext) -> tuple[PreparedBackgroundService, ...]:
    declarations = {item.id: item for item in context.manifest.contributes.background_services}
    actual = _unique_contribution_map(
        "background service",
        ((item.service_id, item) for item in context.contributions.background_services),
    )
    _validate_declared_set("background service", declarations, actual)
    return tuple(
        PreparedBackgroundService(service, declarations[identity].scope)
        for identity, service in actual.items()
    )


def run_drivers(context: PreparationContext) -> tuple[RunDriverRegistration, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in manifest.contributes.run_drivers}
    actual = _unique_contribution_map(
        "Run driver", ((item.driver_id, item) for item in context.contributions.run_drivers)
    )
    _validate_declared_set("Run driver", declarations, actual)
    if actual and "sessions.write" not in {item.id for item in manifest.permissions}:
        raise ContributionValidationError("Run drivers require sessions.write permission")
    return tuple(
        replace(
            item,
            plugin_id=manifest.plugin_id,
            release_id=context.owner.release_id,
            owner=context.owner.key,
        )
        for item in actual.values()
    )


def providers(context: PreparationContext) -> tuple[ProviderRegistration, ...]:
    manifest = context.manifest
    declarations = {item.id: item for item in manifest.contributes.providers}
    actual = _unique_contribution_map(
        "Provider", ((item.provider_id, item) for item in context.contributions.providers)
    )
    _validate_declared_set("Provider", declarations, actual)
    return tuple(
        replace(item, plugin_id=manifest.plugin_id, owner=context.owner.key)
        for item in actual.values()
    )

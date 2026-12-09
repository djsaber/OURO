"""Catalog projections for individual contribution types."""

from __future__ import annotations

from dataclasses import dataclass

from ouro.core.compaction import CompactionStrategyRegistry
from ouro.core.context_providers import RequestProviders
from ouro.core.continuations import RunContinuationRegistry
from ouro.core.observers import ObserverRegistry
from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.core.prompt_policies import PromptPolicyRegistry
from ouro.core.session_controller_registry import SessionControllerRegistry
from ouro.core.tool_policies import ToolPolicyRegistry
from ouro.core.turn_policies import TurnPolicyRegistry
from ouro.plugins.catalog.gates import GenerationGate
from ouro.plugins.contributions.models import PreparedContributionSet
from ouro.plugins.providers import ProviderRegistry
from ouro.plugins.registry import PluginCommandRegistry
from ouro.plugins.run_drivers import RunDriverRegistry
from ouro.tools import ToolRegistry


@dataclass(frozen=True)
class CatalogProjectionTargets:
    tools: ToolRegistry
    observers: ObserverRegistry
    request_providers: RequestProviders
    commands: PluginCommandRegistry
    compaction_strategies: CompactionStrategyRegistry
    providers: ProviderRegistry
    run_drivers: RunDriverRegistry
    continuation_policies: RunContinuationRegistry
    prompt_policies: PromptPolicyRegistry
    turn_policies: TurnPolicyRegistry
    tool_policies: ToolPolicyRegistry
    skills: list[PluginSkillPackage]
    session_controllers: SessionControllerRegistry


def project_prepared_contributions(
    targets: CatalogProjectionTargets,
    *,
    owner: str,
    prepared: PreparedContributionSet,
    gate: GenerationGate,
) -> None:
    from ouro.plugins.contributions.inventory import contribution_type_adapters

    for contribution_type in contribution_type_adapters():
        project = contribution_type.projection
        if project is None:
            continue
        if contribution_type.kind == "tools":
            if prepared.tools:
                project(targets.tools, owner, prepared.registered_tools, gate)
            continue
        if contribution_type.request_registry is not None:
            items = prepared.request_providers.get(contribution_type.kind, ())
            target = contribution_type.request_registry(targets.request_providers)
        else:
            items = getattr(prepared, contribution_type.kind)
            target = getattr(targets, contribution_type.kind)
        if items:
            project(target, owner, items, gate)

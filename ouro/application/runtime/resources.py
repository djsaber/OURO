"""Host services, process registries and the capabilities selected for one Run."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ouro.application.agents.definitions import AgentDefinitionService
from ouro.core.agents import (
    AgentCatalogSnapshot,
    DelegationRecord,
    EffectiveToolRef,
)
from ouro.core.compaction import CompactionStrategyRegistry
from ouro.core.context_providers import ContextProviderRegistry, RequestProviders
from ouro.core.continuations import RunContinuationRegistry
from ouro.core.observers import ObserverRegistry
from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.core.prompt_policies import PromptPolicyRegistry
from ouro.core.run_budget import RunBudgetPolicy
from ouro.core.session_controls import SessionControlState
from ouro.core.state import RunContinuationCheckpoint, RunRecord
from ouro.core.system_prompts import SystemPromptRegistry
from ouro.core.tool_policies import ToolPolicyRegistry
from ouro.core.turn_policies import TurnPolicyRegistry
from ouro.skills import SkillCatalog, SkillDirectory, SkillPackage, SkillRoot
from ouro.skills.models import PluginSkillOwner
from ouro.tools.builtin.agents import agent_control_tools
from ouro.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from ouro.application.agents.service import AgentService
    from ouro.application.runtime.extensions import (
        RuntimeCapabilities,
        RuntimeExtensions,
    )
    from ouro.application.tool_calls import ToolCallCoordinator


@dataclass(slots=True)
class RuntimeHostBindings:
    """Local services supplied once during Host assembly."""

    catalog: RuntimeExtensions | None = None
    agent_definitions: AgentDefinitionService | None = None
    agents: AgentService | None = None
    skill_directory: SkillDirectory = SkillDirectory(None, include_defaults=False)
    include_plugin_skills: bool = True

    def bound_skill_directory(
        self, plugin_skills: tuple[PluginSkillPackage, ...]
    ) -> SkillDirectory:
        if not plugin_skills or not self.include_plugin_skills:
            return self.skill_directory
        packages = tuple(
            SkillPackage(
                directory=skill.directory,
                folder=skill.folder,
                scope=f"plugin:{skill.plugin_id}",
                source="plugin",
                origin="plugin",
                plugin=PluginSkillOwner(
                    plugin_id=skill.plugin_id,
                    plugin_name=skill.plugin_name,
                ),
            )
            for skill in plugin_skills
        )
        return replace(self.skill_directory, packages=(*self.skill_directory.packages, *packages))

    def skill_catalog(
        self,
        workspace: str | None,
        plugin_skills: tuple[PluginSkillPackage, ...],
        *,
        include_disabled: bool = False,
    ) -> tuple[list[SkillRoot], SkillCatalog]:
        return self.bound_skill_directory(plugin_skills).inspect(
            workspace, include_disabled=include_disabled
        )

    async def synchronize(self) -> None:
        if self.catalog is not None:
            await self.catalog.synchronize()


@dataclass(frozen=True)
class RuntimeRegistries:
    """Live process registrations shared by standalone execution and the local plugin host."""

    tools: ToolRegistry = field(default_factory=ToolRegistry)
    observers: ObserverRegistry = field(default_factory=ObserverRegistry)
    request_providers: RequestProviders = field(
        default_factory=lambda: RequestProviders(SystemPromptRegistry(), ContextProviderRegistry())
    )
    compaction: CompactionStrategyRegistry = field(default_factory=CompactionStrategyRegistry)
    continuations: RunContinuationRegistry = field(default_factory=RunContinuationRegistry)
    prompt_policies: PromptPolicyRegistry = field(default_factory=PromptPolicyRegistry)
    tool_policies: ToolPolicyRegistry = field(default_factory=ToolPolicyRegistry)
    turn_policies: TurnPolicyRegistry = field(default_factory=TurnPolicyRegistry)


@dataclass
class RunResources:
    snapshot: RuntimeCapabilities | None = None
    host_tools: ToolRegistry | None = None
    controller_ids: frozenset[str] = frozenset()
    agent_catalog: AgentCatalogSnapshot | None = None
    agent_tools: ToolRegistry | None = None
    tool_names: frozenset[str] | None = None
    tool_refs: tuple[EffectiveToolRef, ...] = ()
    agent_prompt: str = ""
    budget: RunBudgetPolicy | None = None
    tool_calls: ToolCallCoordinator | None = None

    def bind_snapshot(
        self,
        snapshot: RuntimeCapabilities | None,
        host_tools: ToolRegistry,
        active_controllers: Callable[[], set[str]],
    ) -> None:
        """Own the decision lease or a frozen host tool view until the next binding."""
        previous = self.snapshot
        self.snapshot = snapshot
        self.host_tools = host_tools.scoped(active_controllers) if snapshot is None else None
        self.tool_calls = None
        if previous is not None:
            previous.close()

    def bind_controls(self, controls: SessionControlState) -> str | None:
        snapshot = self.snapshot
        unavailable = (
            snapshot.session_controllers.unavailable_controls(controls)
            if snapshot is not None
            else tuple(activation.controller_id for activation in controls.activations)
        )
        self.controller_ids = frozenset(
            activation.controller_id for activation in controls.activations
        ).difference(unavailable)
        return (
            "Required Session controls are unavailable: " + ", ".join(unavailable)
            if unavailable
            else None
        )

    def select_tools(
        self,
        host_tools: ToolRegistry,
        active_controller_ids: Callable[[], set[str]],
    ) -> ToolRegistry:
        """Apply this Run's controller scope, delegation ceiling and Agent controls."""
        if self.snapshot is not None:
            registry = self.snapshot.tools
        else:
            registry = self.host_tools if self.host_tools is not None else host_tools
        scoped = registry.scoped(active_controller_ids)
        tool_names = self.tool_names
        selected = (
            scoped
            if tool_names is None
            else scoped.selected(name for name in scoped.names() if name in tool_names)
        )
        if self.tool_refs:
            ceilings = {reference.public_name: reference for reference in self.tool_refs}
            selected = selected.selected(
                definition.name
                for definition in selected.definitions()
                if definition.name in ceilings
                and ceilings[definition.name].permits(
                    AgentDefinitionService.tool_reference(selected, definition)
                )
            )
        return selected.overlay(self.agent_tools) if self.agent_tools is not None else selected

    def bind_agent_catalog(self, catalog: AgentCatalogSnapshot) -> None:
        """Own the validated control tools for this decision's declared capabilities."""
        if (
            self.agent_catalog is not None
            and self.agent_catalog.entries == catalog.entries
            and self.agent_catalog.spawn_policy == catalog.spawn_policy
        ):
            return
        tools = ToolRegistry()
        tools.replace((), agent_control_tools(catalog))
        tools.freeze()
        self.agent_catalog, self.agent_tools = catalog, tools

    def bind_delegation(self, relation: DelegationRecord | None) -> None:
        self.tool_names = (
            frozenset(tool.public_name for tool in relation.effective_tools)
            if relation is not None
            else None
        )
        self.tool_refs = relation.effective_tools if relation is not None else ()
        self.agent_prompt = relation.definition.system_prompt if relation is not None else ""
        self.budget = relation.budget if relation is not None else None


def continuation_checkpoint(
    run: RunRecord,
    snapshot: RuntimeCapabilities,
    controls: SessionControlState,
) -> RunContinuationCheckpoint | None:
    controllers = snapshot.continuation_controllers(controls)
    previous = run.continuation
    if previous is None or previous.state == "resolved":
        if not controllers:
            return None
        return RunContinuationCheckpoint(controllers=controllers)
    return previous.model_copy(update={"controllers": controllers})

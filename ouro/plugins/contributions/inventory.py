from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal, Protocol

from ouro.core.context_providers import RequestProviders
from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.core.request_providers import OrderedProviderRegistry
from ouro.plugins.catalog import bindings
from ouro.plugins.catalog.gates import GenerationGate
from ouro.plugins.contributions import preparation_rules as prepare
from ouro.plugins.inprocess.adapters import (
    SDKBackgroundService,
    SDKCompactionStrategy,
    adapt_command,
    adapt_context,
    adapt_observer,
    adapt_system_prompt,
)
from ouro.plugins.inprocess.policies import (
    adapt_continuation_policy,
    adapt_prompt_policy,
    adapt_tool_policy,
    adapt_turn_policy,
)
from ouro.plugins.inprocess.session_controls import adapt_session_controller
from ouro.plugins.inprocess.tools import adapt_tool
from ouro.plugins.lifecycle.generation_resources import (
    MCP_RESOURCE_ADAPTER,
    SKILL_RESOURCE_ADAPTER,
    GenerationResourceAdapter,
)
from ouro.plugins.manifest import PluginCapability
from ouro.plugins.providers import adapt_provider
from ouro.plugins.run_drivers import adapt_run_driver
from ouro.plugins.worker import adapters as worker_adapters
from ouro.tools.registry import ToolRegistry


class _Registry[T](Protocol):
    def replace_owner(self, owner: str, registrations: tuple[T, ...], /) -> None: ...


type Projection[Target, T] = Callable[[Target, str, tuple[T, ...], GenerationGate], None]


def register[T](bind: Callable[[T, GenerationGate], T]) -> Projection[_Registry[T], T]:
    """Publish a registry family with its generation gate."""

    def project(
        target: _Registry[T], owner: str, items: tuple[T, ...], gate: GenerationGate
    ) -> None:
        target.replace_owner(owner, tuple(bind(item, gate) for item in items))

    return project


def publish_tools(
    target: ToolRegistry, owner: str, tools: ToolRegistry, gate: GenerationGate
) -> None:
    target._include_registered(owner, tools, lambda tool: bindings.gate_tool(tool, gate))


def publish_skills(
    target: list[PluginSkillPackage],
    owner: str,
    items: tuple[PluginSkillPackage, ...],
    gate: GenerationGate,
) -> None:
    target.extend(items)


class SDKContributionAdapter(Protocol):
    def __call__(self, contribution: Any, /, *, owner_id: str) -> object: ...


@dataclass(frozen=True)
class ContributionTypeAdapter:
    """Closed Host composition record for one stable contribution type."""

    kind: PluginCapability
    preparation: Callable[[prepare.PreparationContext], tuple[object, ...]] | None = None
    projection: Callable[[Any, str, Any, GenerationGate], None] | None = None
    sdk: SDKContributionAdapter | None = None
    worker: worker_adapters.WorkerContributionBuilder | None = None
    resource: GenerationResourceAdapter | None = None

    request_registry: Callable[[RequestProviders], OrderedProviderRegistry] | None = None


def request_provider(
    kind: Literal["context_providers", "system_prompt_providers"],
    registry: Callable[[RequestProviders], OrderedProviderRegistry],
    sdk: SDKContributionAdapter,
    worker: worker_adapters.WorkerContributionBuilder,
) -> ContributionTypeAdapter:
    return ContributionTypeAdapter(
        kind,
        partial(prepare.request_providers, kind),
        register(bindings.gate_handler),
        sdk=sdk,
        worker=worker,
        request_registry=registry,
    )


_CONTRIBUTION_TYPE_ADAPTERS: tuple[ContributionTypeAdapter, ...] = (
    ContributionTypeAdapter(
        "providers",
        prepare.providers,
        register(bindings.gate_provider),
        sdk=adapt_provider,
        worker=worker_adapters.provider,
    ),
    ContributionTypeAdapter(
        "run_drivers",
        prepare.run_drivers,
        register(bindings.gate_driver),
        sdk=adapt_run_driver,
        worker=worker_adapters.run_driver,
    ),
    ContributionTypeAdapter(
        "tools",
        prepare.tools,
        publish_tools,
        sdk=adapt_tool,
        worker=worker_adapters.tool,
    ),
    ContributionTypeAdapter(
        "observers",
        prepare.observers,
        register(bindings.gate_observer),
        sdk=adapt_observer,
        worker=worker_adapters.observer,
    ),
    ContributionTypeAdapter(
        "commands",
        prepare.commands,
        register(bindings.gate_handler),
        sdk=adapt_command,
        worker=worker_adapters.command,
    ),
    request_provider(
        "context_providers",
        lambda providers: providers.observations,
        adapt_context,
        worker_adapters.context_provider,
    ),
    request_provider(
        "system_prompt_providers",
        lambda providers: providers.system_prompts,
        adapt_system_prompt,
        worker_adapters.system_prompt,
    ),
    ContributionTypeAdapter(
        "compaction_strategies",
        prepare.compaction,
        register(bindings.GatedCompactionStrategy),
        sdk=SDKCompactionStrategy,
        worker=worker_adapters.compaction_strategy,
    ),
    ContributionTypeAdapter(
        "skills",
        lambda context: context.resource_skills,
        publish_skills,
        resource=SKILL_RESOURCE_ADAPTER,
    ),
    ContributionTypeAdapter(
        "mcp_servers",
        resource=MCP_RESOURCE_ADAPTER,
    ),
    ContributionTypeAdapter(
        "background_services",
        prepare.background_services,
        sdk=SDKBackgroundService,
        worker=worker_adapters.background_service,
    ),
    ContributionTypeAdapter(
        "continuation_policies",
        partial(prepare.policies, "continuation"),
        register(bindings.gate_handler),
        sdk=adapt_continuation_policy,
        worker=worker_adapters.continuation_policy,
    ),
    ContributionTypeAdapter(
        "prompt_policies",
        partial(prepare.policies, "prompt"),
        register(bindings.gate_handler),
        sdk=adapt_prompt_policy,
        worker=worker_adapters.prompt_policy,
    ),
    ContributionTypeAdapter(
        "turn_policies",
        partial(prepare.policies, "turn"),
        register(bindings.gate_handler),
        sdk=adapt_turn_policy,
        worker=worker_adapters.turn_policy,
    ),
    ContributionTypeAdapter(
        "tool_policies",
        partial(prepare.policies, "tool"),
        register(bindings.gate_handler),
        sdk=adapt_tool_policy,
        worker=worker_adapters.tool_policy,
    ),
    ContributionTypeAdapter(
        "session_controllers",
        prepare.session_controllers,
        register(bindings.gate_session_controller),
        sdk=adapt_session_controller,
        worker=worker_adapters.session_controller,
    ),
)


def contribution_type_adapters() -> tuple[ContributionTypeAdapter, ...]:
    """Return the immutable Host-owned contribution type inventory."""

    return _CONTRIBUTION_TYPE_ADAPTERS


__all__ = [
    "ContributionTypeAdapter",
    "contribution_type_adapters",
]

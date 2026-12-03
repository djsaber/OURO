from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol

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
from ouro.skills.models import SkillMetadata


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


def publish_skills(
    target: dict[str, SkillMetadata],
    owner: str,
    items: tuple[SkillMetadata, ...],
    gate: GenerationGate,
) -> None:
    for skill in items:
        if skill.name in target:
            raise ValueError(f"catalog skill name conflict: {skill.name} ({owner})")
        target[skill.name] = skill


class SDKContributionAdapter(Protocol):
    def __call__(self, contribution: Any, /, *, owner_id: str) -> object: ...


@dataclass(frozen=True)
class ContributionTypeAdapter:
    """Closed Host composition record for one stable contribution type."""

    kind: PluginCapability
    preparation: Callable[[prepare.PreparationContext], tuple[object, ...]] | None = None
    projection: Projection[Any, Any] | None = None
    sdk: SDKContributionAdapter | None = None
    worker: worker_adapters.WorkerContributionBuilder | None = None
    resource: GenerationResourceAdapter | None = None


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
        register(bindings.gate_tool),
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
    ContributionTypeAdapter(
        "context_providers",
        partial(prepare.request_providers, "context_providers"),
        register(bindings.gate_handler),
        sdk=adapt_context,
        worker=worker_adapters.context_provider,
    ),
    ContributionTypeAdapter(
        "system_prompt_providers",
        partial(prepare.request_providers, "system_prompt_providers"),
        register(bindings.gate_handler),
        sdk=adapt_system_prompt,
        worker=worker_adapters.system_prompt,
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

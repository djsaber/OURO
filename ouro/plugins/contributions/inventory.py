from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ouro.plugins.contributions.preparation_adapters import (
    BACKGROUND_SERVICE_PREPARATION_ADAPTER,
    COMMAND_PREPARATION_ADAPTER,
    COMPACTION_PREPARATION_ADAPTER,
    CONTEXT_PROVIDERS,
    CONTINUATION_PREPARATION_ADAPTER,
    OBSERVER_PREPARATION_ADAPTER,
    PROMPT_POLICY_PREPARATION_ADAPTER,
    PROVIDER_PREPARATION_ADAPTER,
    RUN_DRIVER_PREPARATION_ADAPTER,
    SESSION_CONTROLLER_PREPARATION_ADAPTER,
    SKILLS,
    SYSTEM_PROMPT_PROVIDERS,
    TOOL_POLICY_PREPARATION_ADAPTER,
    TOOL_PREPARATION_ADAPTER,
    TURN_POLICY_PREPARATION_ADAPTER,
    ContributionPreparationAdapter,
)
from ouro.plugins.contributions.projection_adapters import (
    COMMAND_PROJECTION_ADAPTER,
    COMPACTION_PROJECTION_ADAPTER,
    CONTINUATION_PROJECTION_ADAPTER,
    OBSERVER_PROJECTION_ADAPTER,
    PROMPT_POLICY_PROJECTION_ADAPTER,
    PROVIDER_PROJECTION_ADAPTER,
    RUN_DRIVER_PROJECTION_ADAPTER,
    SESSION_CONTROLLER_PROJECTION_ADAPTER,
    TOOL_POLICY_PROJECTION_ADAPTER,
    TOOL_PROJECTION_ADAPTER,
    TURN_POLICY_PROJECTION_ADAPTER,
    ContributionProjectionAdapter,
)
from ouro.plugins.inprocess.adapters import (
    SDKBackgroundService,
    SDKCompactionStrategy,
    adapt_command,
    adapt_context,
    adapt_observer,
    adapt_session_controller,
    adapt_system_prompt,
)
from ouro.plugins.inprocess.policies import (
    adapt_continuation_policy,
    adapt_prompt_policy,
    adapt_tool_policy,
    adapt_turn_policy,
)
from ouro.plugins.inprocess.tools import adapt_tool
from ouro.plugins.lifecycle.generation_resources import (
    MCP_RESOURCE_ADAPTER,
    SKILL_RESOURCE_ADAPTER,
    GenerationResourceAdapter,
)
from ouro.plugins.manifest import PluginCapability
from ouro.plugins.providers import adapt_provider
from ouro.plugins.run_drivers import adapt_run_driver
from ouro.plugins.worker.adapters import (
    WorkerContributionBuilder,
    worker_background_services,
    worker_commands,
    worker_compaction_strategies,
    worker_context_providers,
    worker_continuation_policies,
    worker_observers,
    worker_prompt_policies,
    worker_providers,
    worker_run_drivers,
    worker_session_controllers,
    worker_system_prompts,
    worker_tool_policies,
    worker_tools,
    worker_turn_policies,
)


class SDKContributionAdapter(Protocol):
    def __call__(self, contribution: Any, /, *, owner_id: str) -> object: ...


@dataclass(frozen=True)
class ContributionTypeAdapter:
    """Closed Host composition record for one stable contribution type."""

    kind: PluginCapability
    preparation: ContributionPreparationAdapter | None = None
    projection: ContributionProjectionAdapter | None = None
    sdk: SDKContributionAdapter | None = None
    worker: WorkerContributionBuilder | None = None
    resource: GenerationResourceAdapter | None = None


_CONTRIBUTION_TYPE_ADAPTERS: tuple[ContributionTypeAdapter, ...] = (
    ContributionTypeAdapter(
        "providers",
        PROVIDER_PREPARATION_ADAPTER,
        PROVIDER_PROJECTION_ADAPTER,
        sdk=adapt_provider,
        worker=worker_providers,
    ),
    ContributionTypeAdapter(
        "run_drivers",
        RUN_DRIVER_PREPARATION_ADAPTER,
        RUN_DRIVER_PROJECTION_ADAPTER,
        sdk=adapt_run_driver,
        worker=worker_run_drivers,
    ),
    ContributionTypeAdapter(
        "tools",
        TOOL_PREPARATION_ADAPTER,
        TOOL_PROJECTION_ADAPTER,
        sdk=adapt_tool,
        worker=worker_tools,
    ),
    ContributionTypeAdapter(
        "observers",
        OBSERVER_PREPARATION_ADAPTER,
        OBSERVER_PROJECTION_ADAPTER,
        sdk=adapt_observer,
        worker=worker_observers,
    ),
    ContributionTypeAdapter(
        "commands",
        COMMAND_PREPARATION_ADAPTER,
        COMMAND_PROJECTION_ADAPTER,
        sdk=adapt_command,
        worker=worker_commands,
    ),
    ContributionTypeAdapter(
        "context_providers",
        CONTEXT_PROVIDERS,
        CONTEXT_PROVIDERS,
        sdk=adapt_context,
        worker=worker_context_providers,
    ),
    ContributionTypeAdapter(
        "system_prompt_providers",
        SYSTEM_PROMPT_PROVIDERS,
        SYSTEM_PROMPT_PROVIDERS,
        sdk=adapt_system_prompt,
        worker=worker_system_prompts,
    ),
    ContributionTypeAdapter(
        "compaction_strategies",
        COMPACTION_PREPARATION_ADAPTER,
        COMPACTION_PROJECTION_ADAPTER,
        sdk=SDKCompactionStrategy,
        worker=worker_compaction_strategies,
    ),
    ContributionTypeAdapter(
        "skills",
        SKILLS,
        SKILLS,
        resource=SKILL_RESOURCE_ADAPTER,
    ),
    ContributionTypeAdapter(
        "mcp_servers",
        resource=MCP_RESOURCE_ADAPTER,
    ),
    ContributionTypeAdapter(
        "background_services",
        BACKGROUND_SERVICE_PREPARATION_ADAPTER,
        sdk=SDKBackgroundService,
        worker=worker_background_services,
    ),
    ContributionTypeAdapter(
        "continuation_policies",
        CONTINUATION_PREPARATION_ADAPTER,
        CONTINUATION_PROJECTION_ADAPTER,
        sdk=adapt_continuation_policy,
        worker=worker_continuation_policies,
    ),
    ContributionTypeAdapter(
        "prompt_policies",
        PROMPT_POLICY_PREPARATION_ADAPTER,
        PROMPT_POLICY_PROJECTION_ADAPTER,
        sdk=adapt_prompt_policy,
        worker=worker_prompt_policies,
    ),
    ContributionTypeAdapter(
        "turn_policies",
        TURN_POLICY_PREPARATION_ADAPTER,
        TURN_POLICY_PROJECTION_ADAPTER,
        sdk=adapt_turn_policy,
        worker=worker_turn_policies,
    ),
    ContributionTypeAdapter(
        "tool_policies",
        TOOL_POLICY_PREPARATION_ADAPTER,
        TOOL_POLICY_PROJECTION_ADAPTER,
        sdk=adapt_tool_policy,
        worker=worker_tool_policies,
    ),
    ContributionTypeAdapter(
        "session_controllers",
        SESSION_CONTROLLER_PREPARATION_ADAPTER,
        SESSION_CONTROLLER_PROJECTION_ADAPTER,
        sdk=adapt_session_controller,
        worker=worker_session_controllers,
    ),
)


def contribution_type_adapters() -> tuple[ContributionTypeAdapter, ...]:
    """Return the immutable Host-owned contribution type inventory."""

    return _CONTRIBUTION_TYPE_ADAPTERS


__all__ = [
    "ContributionTypeAdapter",
    "contribution_type_adapters",
]

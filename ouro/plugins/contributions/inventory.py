from __future__ import annotations

from dataclasses import dataclass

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
    BACKGROUND_SERVICE_SDK_ADAPTER,
    COMMAND_SDK_ADAPTER,
    COMPACTION_SDK_ADAPTER,
    CONTEXT_SDK_ADAPTER,
    CONTINUATION_SDK_ADAPTER,
    OBSERVER_SDK_ADAPTER,
    PROMPT_POLICY_SDK_ADAPTER,
    PROVIDER_SDK_ADAPTER,
    RUN_DRIVER_SDK_ADAPTER,
    SESSION_CONTROLLER_SDK_ADAPTER,
    SYSTEM_PROMPT_SDK_ADAPTER,
    TOOL_POLICY_SDK_ADAPTER,
    TOOL_SDK_ADAPTER,
    TURN_POLICY_SDK_ADAPTER,
    SDKContributionAdapter,
)
from ouro.plugins.lifecycle.generation_resources import (
    MCP_RESOURCE_ADAPTER,
    SKILL_RESOURCE_ADAPTER,
    GenerationResourceAdapter,
)
from ouro.plugins.manifest import PluginCapability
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
        sdk=PROVIDER_SDK_ADAPTER,
        worker=worker_providers,
    ),
    ContributionTypeAdapter(
        "run_drivers",
        RUN_DRIVER_PREPARATION_ADAPTER,
        RUN_DRIVER_PROJECTION_ADAPTER,
        sdk=RUN_DRIVER_SDK_ADAPTER,
        worker=worker_run_drivers,
    ),
    ContributionTypeAdapter(
        "tools",
        TOOL_PREPARATION_ADAPTER,
        TOOL_PROJECTION_ADAPTER,
        sdk=TOOL_SDK_ADAPTER,
        worker=worker_tools,
    ),
    ContributionTypeAdapter(
        "observers",
        OBSERVER_PREPARATION_ADAPTER,
        OBSERVER_PROJECTION_ADAPTER,
        sdk=OBSERVER_SDK_ADAPTER,
        worker=worker_observers,
    ),
    ContributionTypeAdapter(
        "commands",
        COMMAND_PREPARATION_ADAPTER,
        COMMAND_PROJECTION_ADAPTER,
        sdk=COMMAND_SDK_ADAPTER,
        worker=worker_commands,
    ),
    ContributionTypeAdapter(
        "context_providers",
        CONTEXT_PROVIDERS,
        CONTEXT_PROVIDERS,
        sdk=CONTEXT_SDK_ADAPTER,
        worker=worker_context_providers,
    ),
    ContributionTypeAdapter(
        "system_prompt_providers",
        SYSTEM_PROMPT_PROVIDERS,
        SYSTEM_PROMPT_PROVIDERS,
        sdk=SYSTEM_PROMPT_SDK_ADAPTER,
        worker=worker_system_prompts,
    ),
    ContributionTypeAdapter(
        "compaction_strategies",
        COMPACTION_PREPARATION_ADAPTER,
        COMPACTION_PROJECTION_ADAPTER,
        sdk=COMPACTION_SDK_ADAPTER,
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
        sdk=BACKGROUND_SERVICE_SDK_ADAPTER,
        worker=worker_background_services,
    ),
    ContributionTypeAdapter(
        "continuation_policies",
        CONTINUATION_PREPARATION_ADAPTER,
        CONTINUATION_PROJECTION_ADAPTER,
        sdk=CONTINUATION_SDK_ADAPTER,
        worker=worker_continuation_policies,
    ),
    ContributionTypeAdapter(
        "prompt_policies",
        PROMPT_POLICY_PREPARATION_ADAPTER,
        PROMPT_POLICY_PROJECTION_ADAPTER,
        sdk=PROMPT_POLICY_SDK_ADAPTER,
        worker=worker_prompt_policies,
    ),
    ContributionTypeAdapter(
        "turn_policies",
        TURN_POLICY_PREPARATION_ADAPTER,
        TURN_POLICY_PROJECTION_ADAPTER,
        sdk=TURN_POLICY_SDK_ADAPTER,
        worker=worker_turn_policies,
    ),
    ContributionTypeAdapter(
        "tool_policies",
        TOOL_POLICY_PREPARATION_ADAPTER,
        TOOL_POLICY_PROJECTION_ADAPTER,
        sdk=TOOL_POLICY_SDK_ADAPTER,
        worker=worker_tool_policies,
    ),
    ContributionTypeAdapter(
        "session_controllers",
        SESSION_CONTROLLER_PREPARATION_ADAPTER,
        SESSION_CONTROLLER_PROJECTION_ADAPTER,
        sdk=SESSION_CONTROLLER_SDK_ADAPTER,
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

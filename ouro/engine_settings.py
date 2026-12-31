"""Project current local settings into engine execution policies."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from ouro.adapters.monty import require_runtime
from ouro.app.agents import Agents
from ouro.app.context.programmatic import ProgramDirectory
from ouro.app.context.summary import CompactionSettings
from ouro.config.agents import GENERAL_AGENT_DEFINITION, AgentDefinitionsConfigManager
from ouro.config.prompts import PromptConfigManager
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.context import compose_system_prompt
from ouro.kernel.delegation import AgentDefinition, SpawnPolicy
from ouro.kernel.errors import ConfigError
from ouro.kernel.run import RunBudget
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import JsonObject
from ouro.provider_routing import ConfiguredProviders
from ouro.tools.base import ToolExecutionContext


def agent_profiles(
    profiles: AgentDefinitionsConfigManager, agents: Mapping[str, AgentDefinition] | None
) -> tuple[Mapping[str, AgentDefinition], SpawnPolicy]:
    try:
        current = profiles.snapshot()
    except ConfigError as exc:
        logging.getLogger(__name__).warning("Agent spawning unavailable: %s", exc)
        return {}, SpawnPolicy(allow_write=False, allow_mcp=False)
    if agents is not None:
        return agents, current.runtime.spawn_policy
    definitions = {
        d.agent_id: d.snapshot()
        for d in (GENERAL_AGENT_DEFINITION, *current.definitions)
        if d.agent_id not in current.disabled_agent_ids
    }
    return definitions, current.runtime.spawn_policy


class EngineSettings:
    def __init__(self, resolver: RuntimeSettingsResolver) -> None:
        self.resolver = resolver

    def read(self) -> JsonObject:
        return self.resolver.file.read()

    def update(self, values: JsonObject) -> JsonObject:
        return self.resolver.update(values)

    def tool_context(self, session: SessionSnapshot) -> ToolExecutionContext:
        return ToolExecutionContext(
            workspace=session.meta.workspace,
            max_output_chars=self.resolver.snapshot().tool_execution.max_output_chars,
        )

    def tool_concurrency(self) -> int:
        config = self.resolver.snapshot().tool_execution
        return config.max_concurrency if config.mode == "parallel" else 1

    def program_directory(self, run_code: ToolDefinition) -> ProgramDirectory | None:
        ptc = self.resolver.snapshot().tool_execution.ptc
        if not ptc.enabled:
            return None
        require_runtime()
        return ProgramDirectory(run_code, ptc.tools)

    def compaction_settings(self) -> CompactionSettings:
        config = self.resolver.snapshot().compaction
        selection = config.model
        route = (
            f"{selection.provider_id}/{selection.endpoint_id}"
            if selection.has_dedicated_endpoint
            else "default"
            if selection.use_default_model
            else None
        )
        options = selection.model_dump(
            mode="json",
            include={"temperature", "max_output_tokens", "reasoning"},
            exclude_none=True,
        )
        return CompactionSettings(
            config.strategy_id, config.fallback_strategy_id, config.policy, route, options
        )

    def reviewer_settings(self) -> tuple[str, float]:
        permissions = self.resolver.snapshot().permissions
        return permissions.reviewer_id, permissions.reviewer_timeout_seconds

    def consume_batch(self) -> bool:
        return self.resolver.snapshot().queued_inputs.consumption_mode == "all_at_once"


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    delegation: Agents
    prompts: PromptConfigManager
    routes: ConfiguredProviders
    settings: EngineSettings

    def system_prompt(self, session: SessionSnapshot) -> str:
        link = self.delegation.authority(session)
        prompt = self.prompts.snapshot().config
        return compose_system_prompt(
            prompt.resolve_system_prompt(self.routes.prompt_override(session.meta.model_route)),
            prompt.additional_system_prompt,
            link.definition.get("system_prompt", "") if link else "",
        )

    def budget(self, session: SessionSnapshot) -> RunBudget | None:
        link = self.delegation.authority(session)
        return link.budget if link else self.settings.resolver.snapshot().run_budget

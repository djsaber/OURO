"""Edit agent profiles against the tools and spawn policy of the shared engine."""

import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from ouro.config.agents import (
    GENERAL_AGENT_DEFINITION,
    AgentDefinitionsConfig,
    AgentDefinitionsConfigManager,
)
from ouro.kernel.delegation import (
    AGENT_CONTROL_TOOL_NAMES,
    AgentProfile,
    SpawnPolicy,
    ToolSelection,
)
from ouro.kernel.errors import ConfigError
from ouro.kernel.values import new_id
from ouro.serialization import ApplicationDTO


class AgentDefinitionView(ApplicationDTO):
    agent_id: str
    name: str
    description: str
    tool_selection: ToolSelection
    model: str | None = None
    source: Literal["builtin", "user"]
    editable: bool
    enabled: bool = True
    allowed_by_policy: bool = True
    compatibility: Literal["available", "unavailable"]
    missing_tool_names: tuple[str, ...] = ()


class AgentDefinitionDetail(AgentDefinitionView):
    system_prompt: str


class AgentDefinitionCatalogView(ApplicationDTO):
    policy_restart_required: bool = False
    revision: int
    definitions: tuple[AgentDefinitionView, ...] = ()
    effective_from: Literal["next_decision"] = "next_decision"


class AgentToolOptionView(ApplicationDTO):
    name: str
    description: str
    effect: Literal["read_only", "state_changing", "unknown"]
    owner_id: str


class AgentProfiles:
    def __init__(self, home: Path, capabilities: dict[str, Any]) -> None:
        self.store = AgentDefinitionsConfigManager(home)
        self.policy = SpawnPolicy(**capabilities["spawn_policy"])
        self.tools = tuple(
            AgentToolOptionView(
                name=t["name"],
                description=t["description"],
                effect=t["effect"],
                owner_id=t["owner_id"] or "ouro.host",
            )
            for t in capabilities["tools"]
            if t["name"] not in AGENT_CONTROL_TOOL_NAMES
        )
        self.names = {t.name for t in self.tools}

    def _view(self, profile: AgentProfile, config: AgentDefinitionsConfig) -> AgentDefinitionDetail:
        missing = tuple(n for n in profile.tool_selection.names if n not in self.names)
        builtin = profile.agent_id == GENERAL_AGENT_DEFINITION.agent_id
        return AgentDefinitionDetail(
            agent_id=profile.agent_id,
            name=profile.name,
            description=profile.description,
            tool_selection=profile.tool_selection,
            model=profile.model,
            source="builtin" if builtin else "user",
            editable=not builtin,
            enabled=profile.agent_id not in config.disabled_agent_ids,
            allowed_by_policy=self.policy.allows_agent(profile.agent_id),
            compatibility="unavailable" if missing else "available",
            missing_tool_names=missing,
            system_prompt=profile.system_prompt,
        )

    def list(self) -> AgentDefinitionCatalogView:
        config = self.store.snapshot()
        return AgentDefinitionCatalogView(
            revision=config.revision,
            policy_restart_required=self.policy != config.runtime.spawn_policy,
            definitions=tuple(
                self._view(p, config) for p in (GENERAL_AGENT_DEFINITION, *config.definitions)
            ),
        )

    def get(self, agent_id: str) -> AgentDefinitionDetail:
        config = self.store.snapshot()
        for profile in (GENERAL_AGENT_DEFINITION, *config.definitions):
            if profile.agent_id == agent_id:
                return self._view(profile, config)
        raise ConfigError(f"agent definition not found: {agent_id}")

    @staticmethod
    def new_id(name: str) -> str:
        prefix = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:31].rstrip("-")
        return new_id(prefix if prefix and prefix[0].isalpha() else "agent")

    def save(
        self,
        *,
        agent_id: str | None,
        name: str,
        description: str,
        system_prompt: str,
        tool_selection: ToolSelection,
        model: str | None,
        expected_revision: int,
    ) -> AgentDefinitionCatalogView:
        if missing := sorted(set(tool_selection.names) - self.names):
            raise ConfigError("unknown selected tools: " + ", ".join(missing))
        profile = AgentProfile(
            agent_id=agent_id or self.new_id(name),
            name=name,
            description=description,
            system_prompt=system_prompt,
            tool_selection=tool_selection,
            model=model,
        )
        if agent_id is None:
            self.store.create(profile, expected_revision=expected_revision)
        else:
            current = next(
                (p for p in self.store.snapshot().definitions if p.agent_id == agent_id), None
            )
            if current:
                profile = replace(profile, default_budget=current.default_budget)
            self.store.update(profile, expected_revision=expected_revision)
        return self.list()

    def delete(self, agent_id: str, *, expected_revision: int) -> AgentDefinitionCatalogView:
        self.store.delete(agent_id, expected_revision=expected_revision)
        return self.list()

    def set_enabled(
        self, agent_id: str, *, enabled: bool, expected_revision: int
    ) -> AgentDefinitionCatalogView:
        self.store.set_enabled(agent_id, enabled=enabled, expected_revision=expected_revision)
        return self.list()

    def copy_builtin(
        self, agent_id: str, *, name: str, expected_revision: int
    ) -> AgentDefinitionCatalogView:
        if agent_id != GENERAL_AGENT_DEFINITION.agent_id:
            raise ConfigError(f"builtin agent definition not found: {agent_id}")
        self.store.create(
            replace(GENERAL_AGENT_DEFINITION, name=name, agent_id=self.new_id(name)),
            expected_revision=expected_revision,
        )
        return self.list()

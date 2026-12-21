from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Self

from pydantic import Field, ValidationError, model_validator

from ouro.config.file import JsonConfigFile, atomic_config_update
from ouro.config.providers.manager import ProviderConfigManager
from ouro.kernel.delegation import AgentProfile, ExecutionMode, SpawnPolicy, ToolSelection
from ouro.kernel.errors import ConfigError, InvalidConfigDataError
from ouro.kernel.session import DEFAULT_MODEL
from ouro.serialization import OuroModel

GENERAL_AGENT_DEFINITION = AgentProfile(
    agent_id="general",
    name="General",
    description="A general-purpose subagent for a bounded delegated task.",
    system_prompt=(
        "Complete the delegated task within its scope. Check the result against the brief, "
        "correct any gaps and return the deliverable with evidence and remaining blockers."
    ),
    tool_selection=ToolSelection(mode="all"),
)


MAX_USER_AGENT_DEFINITIONS = 32
RESERVED_AGENT_IDS = frozenset({"general"})

# A tuple replaces the policy. A mapping changes only the named modes.
type ExecutionModeUpdate = tuple[ExecutionMode, ...] | Mapping[ExecutionMode, bool]


class AgentRuntimeConfig(OuroModel):
    """Policy for new subagent delegations."""

    spawn_policy: SpawnPolicy = Field(default_factory=SpawnPolicy)


class AgentDefinitionsConfig(OuroModel):
    runtime: AgentRuntimeConfig = Field(default_factory=AgentRuntimeConfig)
    disabled_agent_ids: tuple[str, ...] = ()
    definitions: tuple[AgentProfile, ...] = Field(
        default=(),
        max_length=MAX_USER_AGENT_DEFINITIONS,
    )

    @model_validator(mode="after")
    def validate_definitions(self) -> Self:
        ids = [item.agent_id for item in self.definitions]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate agent_id")
        reserved = sorted(RESERVED_AGENT_IDS.intersection(ids))
        if reserved:
            raise ValueError("reserved agent ids cannot be user-defined: " + ", ".join(reserved))
        unknown = set(self.disabled_agent_ids) - set(ids) - RESERVED_AGENT_IDS
        if unknown:
            raise ValueError("unknown disabled agent ids: " + ", ".join(sorted(unknown)))
        return self


class AgentDefinitionsConfigManager:
    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root, name="agents.json")

    @property
    def file(self) -> JsonConfigFile:
        return self._file

    @staticmethod
    def parse_raw(raw_document: Mapping[str, object]) -> AgentDefinitionsConfig:
        try:
            raw = raw_document.get("agents", {})
            if raw is None:
                raw = {}
            if not isinstance(raw, Mapping):
                raise ConfigError("agents config must be an object")
            return AgentDefinitionsConfig.model_validate(dict(raw))
        except (ConfigError, ValidationError) as exc:
            raise InvalidConfigDataError(
                "invalid agents config: persisted data failed validation"
            ) from exc

    def snapshot(self) -> AgentDefinitionsConfig:
        return self.parse_raw(self._file.read())

    @atomic_config_update
    def create(self, definition: AgentProfile) -> AgentDefinitionsConfig:
        if definition.agent_id in RESERVED_AGENT_IDS:
            raise ConfigError(f"agent_id is reserved: {definition.agent_id}")
        if definition.model == DEFAULT_MODEL:
            ProviderConfigManager(self._file.root).require_default_route()
        current = self.snapshot()
        if any(item.agent_id == definition.agent_id for item in current.definitions):
            raise ConfigError(f"agent definition already exists: {definition.agent_id}")
        return self._save(
            runtime=current.runtime,
            disabled_agent_ids=current.disabled_agent_ids,
            definitions=(*current.definitions, definition),
        )

    @atomic_config_update
    def update(
        self, definition: AgentProfile, *, preserve_budget: bool = False
    ) -> AgentDefinitionsConfig:
        if definition.agent_id in RESERVED_AGENT_IDS:
            raise ConfigError(f"builtin agent definition is immutable: {definition.agent_id}")
        if definition.model == DEFAULT_MODEL:
            ProviderConfigManager(self._file.root).require_default_route()
        current = self.snapshot()
        existing = next(
            (item for item in current.definitions if item.agent_id == definition.agent_id), None
        )
        if existing is None:
            raise ConfigError(f"agent definition not found: {definition.agent_id}")
        updated = (
            replace(definition, default_budget=existing.default_budget)
            if preserve_budget
            else definition
        )
        return self._save(
            runtime=current.runtime,
            disabled_agent_ids=current.disabled_agent_ids,
            definitions=tuple(
                updated if item.agent_id == definition.agent_id else item
                for item in current.definitions
            ),
        )

    @atomic_config_update
    def delete(self, agent_id: str) -> AgentDefinitionsConfig:
        if agent_id in RESERVED_AGENT_IDS:
            raise ConfigError(f"builtin agent definition is immutable: {agent_id}")
        current = self.snapshot()
        if not any(item.agent_id == agent_id for item in current.definitions):
            raise ConfigError(f"agent definition not found: {agent_id}")
        return self._save(
            runtime=current.runtime,
            disabled_agent_ids=tuple(
                item for item in current.disabled_agent_ids if item != agent_id
            ),
            definitions=tuple(item for item in current.definitions if item.agent_id != agent_id),
        )

    @atomic_config_update
    def set_enabled(self, agent_id: str, *, enabled: bool) -> AgentDefinitionsConfig:
        current = self.snapshot()
        if agent_id not in RESERVED_AGENT_IDS and not any(
            item.agent_id == agent_id for item in current.definitions
        ):
            raise ConfigError(f"agent definition not found: {agent_id}")
        disabled = set(current.disabled_agent_ids)
        if enabled:
            disabled.discard(agent_id)
        else:
            disabled.add(agent_id)
        return self._save(
            runtime=current.runtime,
            disabled_agent_ids=tuple(sorted(disabled)),
            definitions=current.definitions,
        )

    @atomic_config_update
    def update_runtime(self, runtime: AgentRuntimeConfig) -> AgentDefinitionsConfig:
        current = self.snapshot()
        return self._save(
            runtime=runtime,
            disabled_agent_ids=current.disabled_agent_ids,
            definitions=current.definitions,
        )

    @atomic_config_update
    def update_runtime_policy(
        self,
        *,
        allowed_agent_id_patterns: tuple[str, ...] | None = None,
        allowed_model_patterns: tuple[str, ...] | None = None,
        allowed_execution_modes: ExecutionModeUpdate | None = None,
        allow_write: bool | None = None,
        allow_mcp: bool | None = None,
    ) -> AgentDefinitionsConfig:
        current = self.snapshot()
        if isinstance(allowed_execution_modes, Mapping):
            modes: tuple[ExecutionMode, ...] = ("sync", "async")
            allowed = current.runtime.spawn_policy.allowed_execution_modes
            allowed_execution_modes = tuple(
                mode for mode in modes if allowed_execution_modes.get(mode, mode in allowed)
            )
            if not allowed_execution_modes:
                raise ConfigError("At least one execution mode is required")
        policy_updates = {
            name: value
            for name, value in (
                ("allowed_agent_id_patterns", allowed_agent_id_patterns),
                ("allowed_model_patterns", allowed_model_patterns),
                ("allowed_execution_modes", allowed_execution_modes),
                ("allow_write", allow_write),
                ("allow_mcp", allow_mcp),
            )
            if value is not None
        }
        try:
            runtime = AgentRuntimeConfig.model_validate(
                {"spawn_policy": asdict(current.runtime.spawn_policy) | policy_updates}
            )
        except ValueError as exc:
            raise ConfigError(f"invalid Agent runtime config: {exc}") from exc
        return self._save(
            runtime=runtime,
            disabled_agent_ids=current.disabled_agent_ids,
            definitions=current.definitions,
        )

    def _save(
        self,
        *,
        runtime: AgentRuntimeConfig,
        disabled_agent_ids: tuple[str, ...],
        definitions: tuple[AgentProfile, ...],
    ) -> AgentDefinitionsConfig:
        try:
            config = AgentDefinitionsConfig(
                runtime=runtime,
                disabled_agent_ids=disabled_agent_ids,
                definitions=definitions,
            )
        except ValidationError as exc:
            raise ConfigError(f"invalid agents config: {exc}") from exc
        raw = deepcopy(self._file.read())
        raw["agents"] = config.model_dump(mode="json")
        self._file._write_unlocked(raw)
        return config


__all__ = [
    "AgentDefinitionsConfig",
    "AgentDefinitionsConfigManager",
    "AgentRuntimeConfig",
    "ExecutionModeUpdate",
    "MAX_USER_AGENT_DEFINITIONS",
    "RESERVED_AGENT_IDS",
]

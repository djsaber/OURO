from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Self

from pydantic import Field, ValidationError, model_validator

from ouro.config.file import JsonConfigFile, atomic_config_update
from ouro.config.providers.manager import ProviderConfigManager
from ouro.kernel.delegation import AgentProfile, SpawnPolicy, ToolSelection
from ouro.kernel.errors import ConfigError, InvalidConfigDataError
from ouro.kernel.session import DEFAULT_MODEL
from ouro.serialization import OuroModel

GENERAL_AGENT_DEFINITION = AgentProfile(
    agent_id="general",
    name="General",
    description="A general-purpose subagent for a bounded delegated task.",
    system_prompt=(
        "Work independently on the delegated task. Use only the available tools and return "
        "a concise result with evidence, verification, and unresolved questions."
    ),
    tool_selection=ToolSelection(mode="all"),
)


MAX_USER_AGENT_DEFINITIONS = 32
RESERVED_AGENT_IDS = frozenset({"general"})


class AgentRuntimeConfig(OuroModel):
    """Process-start policy for subagent dispatch."""

    spawn_policy: SpawnPolicy = Field(default_factory=SpawnPolicy)


class AgentDefinitionsConfig(OuroModel):
    revision: int = Field(default=0, ge=0)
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

    def snapshot(self) -> AgentDefinitionsConfig:
        try:
            raw = self._file.read().get("agents", {})
            if raw is None:
                raw = {}
            if not isinstance(raw, Mapping):
                raise ConfigError("agents config must be an object")
            return AgentDefinitionsConfig.model_validate(dict(raw))
        except (ConfigError, ValidationError) as exc:
            raise InvalidConfigDataError(
                "invalid agents config: persisted data failed validation"
            ) from exc

    @atomic_config_update
    def create(
        self,
        definition: AgentProfile,
        *,
        expected_revision: int,
    ) -> AgentDefinitionsConfig:
        if definition.agent_id in RESERVED_AGENT_IDS:
            raise ConfigError(f"agent_id is reserved: {definition.agent_id}")
        if definition.model == DEFAULT_MODEL:
            ProviderConfigManager(self._file.root).require_default_route()
        current = self._require_revision(expected_revision)
        if any(item.agent_id == definition.agent_id for item in current.definitions):
            raise ConfigError(f"agent definition already exists: {definition.agent_id}")
        return self._save(
            current.model_copy(
                update={
                    "revision": current.revision + 1,
                    "definitions": (*current.definitions, definition),
                }
            )
        )

    @atomic_config_update
    def update(
        self,
        definition: AgentProfile,
        *,
        expected_revision: int,
    ) -> AgentDefinitionsConfig:
        if definition.agent_id in RESERVED_AGENT_IDS:
            raise ConfigError(f"builtin agent definition is immutable: {definition.agent_id}")
        if definition.model == DEFAULT_MODEL:
            ProviderConfigManager(self._file.root).require_default_route()
        current = self._require_revision(expected_revision)
        if not any(item.agent_id == definition.agent_id for item in current.definitions):
            raise ConfigError(f"agent definition not found: {definition.agent_id}")
        return self._save(
            AgentDefinitionsConfig(
                revision=current.revision + 1,
                runtime=current.runtime,
                disabled_agent_ids=current.disabled_agent_ids,
                definitions=tuple(
                    definition if item.agent_id == definition.agent_id else item
                    for item in current.definitions
                ),
            )
        )

    @atomic_config_update
    def delete(self, agent_id: str, *, expected_revision: int) -> AgentDefinitionsConfig:
        if agent_id in RESERVED_AGENT_IDS:
            raise ConfigError(f"builtin agent definition is immutable: {agent_id}")
        current = self._require_revision(expected_revision)
        if not any(item.agent_id == agent_id for item in current.definitions):
            raise ConfigError(f"agent definition not found: {agent_id}")
        return self._save(
            AgentDefinitionsConfig(
                revision=current.revision + 1,
                runtime=current.runtime,
                disabled_agent_ids=tuple(
                    item for item in current.disabled_agent_ids if item != agent_id
                ),
                definitions=tuple(
                    item for item in current.definitions if item.agent_id != agent_id
                ),
            )
        )

    @atomic_config_update
    def set_enabled(
        self, agent_id: str, *, enabled: bool, expected_revision: int
    ) -> AgentDefinitionsConfig:
        current = self._require_revision(expected_revision)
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
            current.model_copy(
                update={
                    "revision": current.revision + 1,
                    "disabled_agent_ids": tuple(sorted(disabled)),
                }
            )
        )

    @atomic_config_update
    def update_runtime(
        self,
        runtime: AgentRuntimeConfig,
        *,
        expected_revision: int,
    ) -> AgentDefinitionsConfig:
        current = self._require_revision(expected_revision)
        try:
            validated = AgentRuntimeConfig.model_validate(runtime.model_dump())
        except ValueError as exc:
            raise ConfigError(f"invalid Agent runtime config: {exc}") from exc
        return self._save(
            AgentDefinitionsConfig(
                revision=current.revision + 1,
                runtime=validated,
                disabled_agent_ids=current.disabled_agent_ids,
                definitions=current.definitions,
            )
        )

    def _require_revision(self, expected_revision: int) -> AgentDefinitionsConfig:
        current = self.snapshot()
        if current.revision != expected_revision:
            raise ConfigError(
                f"agents revision conflict: expected {expected_revision}, found {current.revision}"
            )
        return current

    def _save(self, config: AgentDefinitionsConfig) -> AgentDefinitionsConfig:
        try:
            validated = AgentDefinitionsConfig.model_validate(config.model_dump())
        except ValidationError as exc:
            raise ConfigError(f"invalid agents config: {exc}") from exc
        raw = deepcopy(self._file.read())
        raw["agents"] = validated.model_dump(mode="json")
        self._file.write(raw)
        return validated


__all__ = [
    "AgentDefinitionsConfig",
    "AgentDefinitionsConfigManager",
    "AgentRuntimeConfig",
    "MAX_USER_AGENT_DEFINITIONS",
    "RESERVED_AGENT_IDS",
]

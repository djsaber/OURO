from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ouro.config.agents import (
    MAX_USER_AGENT_DEFINITIONS,
    AgentDefinitionsConfigManager,
    AgentRuntimeConfig,
)
from ouro.kernel.delegation import AgentProfile, SpawnPolicy, ToolSelection
from ouro.kernel.errors import ConfigError


def _definition(agent_id: str = "reviewer") -> AgentProfile:
    return AgentProfile(
        agent_id=agent_id,
        name="Reviewer",
        description="Review a bounded task.",
        system_prompt="Inspect evidence before reaching a conclusion.",
        tool_selection=ToolSelection(mode="selected", names=("Read",)),
    )


def test_agent_definition_config_crud(tmp_path) -> None:
    manager = AgentDefinitionsConfigManager(tmp_path)
    assert manager.snapshot().definitions == ()

    created = manager.create(_definition())
    assert [item.agent_id for item in created.definitions] == ["reviewer"]

    renamed = replace(_definition(), name="Code reviewer")
    updated = manager.update(renamed)
    assert updated.definitions[0].name == "Code reviewer"

    deleted = manager.delete("reviewer")
    assert deleted.definitions == ()


def test_agent_definition_config_rejects_builtin_override_and_ignores_unknown_fields(
    tmp_path,
) -> None:
    manager = AgentDefinitionsConfigManager(tmp_path)

    with pytest.raises(ConfigError, match="reserved"):
        manager.create(_definition("general"))

    path = tmp_path / "config" / "agents.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "agents": {
                    "definitions": [{**_definition().snapshot(), "extra": True}],
                }
            }
        ),
        encoding="utf-8",
    )
    snapshot = manager.snapshot()

    assert [item.agent_id for item in snapshot.definitions] == ["reviewer"]
    assert "extra" not in snapshot.definitions[0].snapshot()


def test_agent_definition_mutation_preserves_other_config_sections(tmp_path) -> None:
    path = tmp_path / "config" / "agents.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"prompts":{"system":"keep"}}', encoding="utf-8")

    AgentDefinitionsConfigManager(tmp_path).create(_definition())

    assert json.loads(path.read_text(encoding="utf-8"))["prompts"] == {"system": "keep"}


def test_agent_definition_limit_is_rejected_before_persisting_invalid_config(tmp_path) -> None:
    manager = AgentDefinitionsConfigManager(tmp_path)
    for index in range(MAX_USER_AGENT_DEFINITIONS):
        manager.create(_definition(f"reviewer-{index}"))

    with pytest.raises(ConfigError, match="invalid agents config"):
        manager.create(_definition("one-too-many"))

    snapshot = manager.snapshot()
    assert len(snapshot.definitions) == MAX_USER_AGENT_DEFINITIONS


def test_agent_runtime_config_defaults_and_update_preserve_definitions(tmp_path) -> None:
    manager = AgentDefinitionsConfigManager(tmp_path)
    initial = manager.snapshot()
    assert initial.runtime.spawn_policy.allowed_agent_id_patterns == ("*",)

    created = manager.create(_definition())
    updated = manager.update_runtime(
        AgentRuntimeConfig(
            spawn_policy=SpawnPolicy(
                allowed_agent_id_patterns=("review*",),
            ),
        ),
    )

    assert updated.definitions == created.definitions
    assert updated.runtime.spawn_policy.allowed_agent_id_patterns == ("review*",)


def test_agent_runtime_config_rejects_invalid_spawn_policy(tmp_path) -> None:
    manager = AgentDefinitionsConfigManager(tmp_path)
    path = tmp_path / "config" / "agents.json"
    path.parent.mkdir(parents=True)

    runtime: object
    for runtime in (
        {"spawn_policy": {"allowed_execution_modes": []}},
        {"spawn_policy": {"allowed_model_patterns": []}},
    ):
        path.write_text(
            json.dumps({"agents": {"runtime": runtime}}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="invalid agents config"):
            manager.snapshot()


def test_partial_runtime_policy_updates_merge_atomically(tmp_path) -> None:
    first = AgentDefinitionsConfigManager(tmp_path)
    second = AgentDefinitionsConfigManager(tmp_path)
    first.update_runtime_policy(allow_write=False)
    merged = second.update_runtime_policy(allow_mcp=False)
    assert merged.runtime.spawn_policy.allow_write is False
    assert merged.runtime.spawn_policy.allow_mcp is False
    assert merged.runtime.spawn_policy.allowed_model_patterns == ("*",)


def test_mode_change_cannot_reenable_a_mode_disabled_by_another_window(tmp_path) -> None:
    first = AgentDefinitionsConfigManager(tmp_path)
    second = AgentDefinitionsConfigManager(tmp_path)
    first.update_runtime_policy(allowed_execution_modes={"async": False})
    with pytest.raises(ConfigError, match="At least one execution mode"):
        second.update_runtime_policy(allowed_execution_modes={"sync": False})
    assert first.snapshot().runtime.spawn_policy.allowed_execution_modes == ("sync",)


def test_agent_definition_approval_and_unattended_persistence_and_validation(tmp_path) -> None:
    manager = AgentDefinitionsConfigManager(tmp_path)
    inherited = manager.create(_definition("inherit-worker"))
    assert inherited.definitions[0].approval_mode is None
    assert inherited.definitions[0].unattended is None

    fixed = manager.create(
        replace(_definition("fixed-worker"), approval_mode="full_auto", unattended=False)
    )
    fixed_item = next(item for item in fixed.definitions if item.agent_id == "fixed-worker")
    assert fixed_item.approval_mode == "full_auto"
    assert fixed_item.unattended is False

    reloaded = AgentDefinitionsConfigManager(tmp_path).snapshot()
    reloaded_fixed = next(item for item in reloaded.definitions if item.agent_id == "fixed-worker")
    assert reloaded_fixed.approval_mode == "full_auto"
    assert reloaded_fixed.unattended is False

    with pytest.raises(ValueError, match="approval_mode"):
        AgentProfile(
            agent_id="bad",
            name="Bad",
            description="Invalid mode.",
            system_prompt="Invalid.",
            approval_mode="inherit",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="unattended"):
        AgentProfile(
            agent_id="bad2",
            name="Bad2",
            description="Invalid unattended.",
            system_prompt="Invalid.",
            unattended=1,  # type: ignore[arg-type]
        )

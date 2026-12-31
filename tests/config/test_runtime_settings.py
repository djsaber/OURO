from __future__ import annotations

import pytest

from ouro.config.compaction import CompactionConfig
from ouro.config.file import JsonConfigFile
from ouro.config.queued_inputs import QueuedInputConfig
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.config.tool_execution import ToolExecutionConfig
from ouro.kernel.context import CompactionPolicy
from ouro.kernel.errors import ConfigError


def test_settings_follow_external_updates_and_file_removal(tmp_path):
    resolver = RuntimeSettingsResolver(tmp_path)
    initial = resolver.snapshot()
    manager = RuntimeSettingsResolver(tmp_path)
    manager.save_compaction(CompactionConfig(policy=CompactionPolicy(trigger_ratio=0.6)))
    updated = resolver.snapshot()
    assert updated.compaction.policy.trigger_ratio == 0.6
    assert initial.compaction.policy.trigger_ratio == 0.8
    resolver.file.path.unlink()
    assert resolver.snapshot().compaction.policy.trigger_ratio == 0.8


def test_invalid_update_never_reuses_old_settings_and_can_be_corrected(tmp_path):
    resolver = RuntimeSettingsResolver(tmp_path)
    resolver.snapshot()
    config = JsonConfigFile(tmp_path)
    config.write({"compaction": {"policy": {"trigger_ratio": 0.1, "target_ratio": 0.2}}})
    for _ in range(2):
        with pytest.raises(ConfigError, match="target_ratio"):
            resolver.snapshot()
    config.write({"compaction": {"policy": {"trigger_ratio": 0.7}}})
    assert resolver.snapshot().compaction.policy.trigger_ratio == 0.7


def test_optional_sections_keep_existing_null_semantics(tmp_path):
    JsonConfigFile(tmp_path).write(
        {"permissions": None, "tool_execution": None, "queued_inputs": None, "skills": {}}
    )
    settings = RuntimeSettingsResolver(tmp_path).snapshot()
    assert settings.permissions.tools == {}
    assert settings.queued_inputs.consumption_mode == "one_by_one"


@pytest.mark.parametrize(
    "section",
    ["permissions", "queued_inputs", "skills", "compaction", "run_budget", "tool_execution"],
)
def test_every_section_accepts_null_and_rejects_typos(tmp_path, section):
    config = RuntimeSettingsResolver(tmp_path)
    initial = config.snapshot()
    config.file.write({section: None})
    assert config.snapshot() == initial
    with pytest.raises(ConfigError, match="typo"):
        config.update({section: {"typo": True}})
    assert config.file.read() == {section: None}


@pytest.mark.parametrize("legacy", [{"paths": ["somewhere"]}, {"installed": []}])
def test_only_structured_skill_paths_are_accepted(tmp_path, legacy):
    with pytest.raises(ConfigError):
        RuntimeSettingsResolver(tmp_path).update({"skills": legacy})


def test_runtime_patch_checks_program_support_before_publication(tmp_path):
    def unavailable():
        raise ConfigError("no runtime")

    config = RuntimeSettingsResolver(tmp_path, check_ptc=unavailable)
    with pytest.raises(ConfigError, match="no runtime"):
        config.update({"tool_execution": {"ptc": {"enabled": True}}})
    assert not config.file.path.exists()


@pytest.mark.parametrize(
    "options",
    [
        {"headers": {"X-Test": {"source": "literal", "value": "test"}}},
        {"extra": {"model": "override"}},
        {"protocol": "openai-chat-completions", "extra": {"response_format": {}}},
    ],
)
async def test_connection_probe_rejects_invalid_options_before_io(tmp_path, options):
    from ouro.bootstrap import check_wire_provider
    from ouro.config.provider_models import ProviderRuntimeOptions

    with pytest.raises(ConfigError, match="HTTP headers|request options|structured output"):
        await check_wire_provider(tmp_path, ProviderRuntimeOptions(**options))


@pytest.mark.parametrize("section", [QueuedInputConfig, ToolExecutionConfig])
def test_direct_section_validation_rejects_unknown_fields(section):
    with pytest.raises(ValueError, match="typo"):
        section.model_validate({"typo": True})

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from ouro.application.contracts.configuration import CompactionConfigInput, CredentialStatus
from ouro.config import openai_chat_completions_effort_reasoning
from ouro.config.prompts import PromptDraft
from ouro.core.errors import ConfigError
from ouro.core.reasoning import ReasoningRequest
from ouro.local_application import LocalApplication
from ouro.local_configuration import build_local_configuration
from ouro.local_locks import FileMutationLock
from ouro.mcp import MCPServerConfigUpdate


@pytest.mark.parametrize(
    "state,configured,available",
    [
        ("managed", True, None),
        ("not_required", False, True),
        ("configured", True, True),
        ("missing", False, False),
        ("missing", True, False),
    ],
)
def test_credential_availability_is_derived_from_state(state, configured, available):
    status = CredentialStatus(reference="fixture", state=state, configured=configured)

    assert status.available is available
    assert status.model_dump(mode="json")["available"] is available
    assert status.model_copy(update={"state": "managed"}).available is None


def test_configuration_overview_exposes_typed_defaults(tmp_path) -> None:
    overview = build_local_configuration(tmp_path).overview()

    assert overview.config_path.endswith("config.json")
    assert overview.providers.default_provider_id is None
    assert overview.providers.providers == []
    assert overview.prompt.config.system_prompt is None
    assert overview.permissions.tools == {}
    assert overview.tool_execution.mode == "sequential"
    assert overview.queued_inputs.consumption_mode == "one_by_one"
    assert overview.run_budget.max_model_rounds is None
    assert overview.agents.revision == 0
    assert overview.agents.spawn_policy.allowed_agent_id_patterns == ("*",)
    assert overview.compaction.model.has_dedicated_endpoint is False
    assert overview.mcp.servers == []


def test_mcp_configuration_is_exposed_only_through_redacted_application_views(
    tmp_path,
) -> None:
    facade = build_local_configuration(tmp_path)
    saved = facade.save_mcp_server(
        None,
        MCPServerConfigUpdate(
            name="Remote",
            transport="http",
            url="https://mcp.example.test/service?token=url-secret",
            headers={"Authorization": "Bearer header-secret"},
            credential_refs={"Authorization": "inline:credential-secret"},
        ),
    )

    payload = facade.mcp_catalog().model_dump_json()
    server = facade.mcp_server(saved.server_id)
    assert saved.server_id not in payload
    assert "server_id" not in payload
    assert "url-secret" not in payload
    assert "header-secret" not in payload
    assert "credential-secret" not in payload
    assert server.url == "https://mcp.example.test/service"
    assert server.headers == {"Authorization": "***"}
    assert server.credential_refs == {"Authorization": "inline:***"}


def test_provider_commands_return_safe_views_and_explicit_effect_scope(
    tmp_path,
    monkeypatch,
) -> None:
    facade = build_local_configuration(tmp_path)
    monkeypatch.delenv("GLM_API_KEY", raising=False)

    saved = facade.add_provider(
        display_name="GLM",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
        api_key_env="GLM_API_KEY",
    )
    assert saved.change is not None
    assert saved.change.effective_from == "next_request"
    provider_id = saved.changed_provider_id
    assert provider_id is not None
    assert facade.provider(provider_id).credential.state == "missing"

    endpoints = facade.add_endpoint(
        provider_id,
        display_name="Reasoning",
        model="model-name",
        reasoning=openai_chat_completions_effort_reasoning(
            supported_efforts=("low", "high"),
            default=ReasoningRequest(mode="enabled", effort="high"),
        ),
        make_default=True,
    )
    endpoint_id = endpoints.changed_endpoint_id
    assert endpoint_id is not None
    assert endpoints.default_endpoint == endpoint_id
    assert endpoints.endpoints[0].reasoning.capability.default.effort == "high"

    facade.use_provider(provider_id)
    monkeypatch.setenv("GLM_API_KEY", "top-secret")
    provider = facade.provider()

    assert provider.provider_id == provider_id
    assert provider.display_name == "GLM"
    assert provider.credential.reference == "env:GLM_API_KEY"
    assert provider.credential.state == "configured"
    assert "top-secret" not in provider.model_dump_json()


def test_concurrent_partial_provider_retry_edits_preserve_both_changes(tmp_path, monkeypatch):
    facade = build_local_configuration(tmp_path)
    provider_id = facade.add_provider(
        display_name="Gateway",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
    ).changed_provider_id
    assert provider_id is not None
    waiting = Event()
    acquire = FileMutationLock.acquire

    def observed_acquire(lock, **kwargs):
        waiting.set()
        return acquire(lock, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with facade.providers.mutation():
            monkeypatch.setattr(FileMutationLock, "acquire", observed_acquire)
            queued = pool.submit(facade.update_provider, provider_id, retry_max_attempts=4)
            assert waiting.wait(5)
            facade.update_provider(provider_id, retry_backoff_multiplier=3)
        queued.result(timeout=10)

    retry = build_local_configuration(tmp_path).provider(provider_id).retry_policy
    assert retry.max_attempts == 4
    assert retry.backoff_multiplier == 3


def test_provider_detail_uses_one_snapshot_per_request(tmp_path, monkeypatch):
    facade = build_local_configuration(tmp_path)
    identity = facade.add_provider(display_name="First", provider_type="openai").changed_provider_id
    facade.use_provider(identity)
    first = facade.providers.snapshot(include_builtin=False)
    facade.update_provider_settings(identity, display_name="Second")
    second = facade.providers.snapshot(include_builtin=False)
    snapshots = iter((first, second))
    monkeypatch.setattr(facade.providers, "snapshot", lambda *, include_builtin: next(snapshots))
    assert facade.provider().display_name == "First"
    assert facade.provider(identity).display_name == "Second"


@pytest.mark.parametrize("secret", ("inline-secret", "env:LITERAL_API_KEY"))
def test_inline_provider_credential_is_never_exposed(tmp_path, secret) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(
        display_name="Local",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
        api_key=secret,
    )

    assert created.changed_provider_id is not None
    payload = facade.provider(created.changed_provider_id).model_dump_json()

    assert secret not in payload
    assert "inline:***" in payload
    stored = facade.providers.get_provider(created.changed_provider_id).credential_ref
    assert stored.type == "inline"
    assert stored.value == secret


def test_configuration_section_commands_preserve_other_sections(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)

    prompt = facade.save_prompt(
        "replacement",
        PromptDraft(text="Custom prompt", enabled=True),
        expected_revision=0,
    )
    permissions = facade.set_tool_permission("Bash", "approval")
    plugin_permissions = facade.set_plugin_permission("dev.ouro.deploy", "deny")
    execution = facade.update_tool_execution(mode="parallel", max_concurrency=3)
    queued = facade.update_queued_inputs(consumption_mode="all_at_once")
    budget = facade.update_run_budget(max_model_rounds=8, max_elapsed_seconds=60)
    agents = facade.update_agent_runtime(
        expected_revision=0,
        allowed_agent_id_patterns=("general", "review-*"),
    )
    compaction = facade.update_compaction_model(
        provider_id="faux",
        endpoint_id="summary",
        temperature=0.1,
        max_output_tokens=2048,
    )

    assert prompt.change is not None and prompt.change.effective_from == "next_request"
    assert permissions.tools == {"Bash": "approval"}
    assert plugin_permissions.plugins == {"dev.ouro.deploy": "deny"}
    assert execution.mode == "parallel"
    assert queued.consumption_mode == "all_at_once"
    assert budget.max_model_rounds == 8
    assert agents.revision == 1
    assert agents.spawn_policy.allowed_agent_id_patterns == ("general", "review-*")
    assert agents.change is not None
    assert agents.change.effective_from == "next_runtime"
    assert compaction.model.max_output_tokens == 2048

    overview = build_local_configuration(tmp_path).overview()
    assert overview.prompt.config.system_prompt == "Custom prompt"
    assert overview.permissions.tools == {"Bash": "approval"}
    assert overview.permissions.plugins == {"dev.ouro.deploy": "deny"}
    assert overview.tool_execution.max_concurrency == 3
    assert overview.queued_inputs.consumption_mode == "all_at_once"
    assert overview.run_budget.max_elapsed_seconds == 60
    assert overview.compaction.model.temperature == 0.1


def test_queued_input_update_returns_its_own_commit(tmp_path, monkeypatch) -> None:
    facade = build_local_configuration(tmp_path)
    update = facade.queued_inputs.update

    def update_then_replace(*, consumption_mode):
        saved = update(consumption_mode=consumption_mode)
        update(consumption_mode="one_by_one")
        return saved

    monkeypatch.setattr(facade.queued_inputs, "update", update_then_replace)
    saved = facade.update_queued_inputs(consumption_mode="all_at_once")

    assert saved.consumption_mode == "all_at_once"
    assert facade.queued_input_config().consumption_mode == "one_by_one"


def test_invalid_tool_config_cannot_be_overwritten_by_partial_edit(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    file = facade.tool_execution.file
    file.write({"tool_execution": {"max_concurrency": 0}, "other": {"keep": True}})
    original = file.path.read_bytes()

    with pytest.raises(ConfigError, match="max_concurrency"):
        facade.update_tool_execution(max_concurrency=2)

    assert file.path.read_bytes() == original


def test_complete_compaction_configuration_is_saved_atomically(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)

    saved = facade.save_compaction(
        CompactionConfigInput(
            strategy_id="builtin.llm_summary",
            auto_enabled=False,
            trigger_ratio=0.75,
            target_ratio=0.25,
            provider_id="faux",
            endpoint_id="summary",
            temperature=0.2,
            max_output_tokens=2048,
        )
    )

    assert saved.policy == {
        "auto_enabled": False,
        "trigger_ratio": 0.75,
        "target_ratio": 0.25,
    }
    assert saved.model.provider_id == "faux"
    assert saved.model.max_output_tokens == 2048
    assert saved.change is not None and saved.change.effective_from == "next_request"

    with pytest.raises(ConfigError, match="target_ratio"):
        facade.save_compaction(
            CompactionConfigInput(
                strategy_id="builtin.llm_summary",
                trigger_ratio=0.4,
                target_ratio=0.5,
            )
        )
    assert facade.compaction_config() == saved.model_copy(update={"change": None})


def test_compaction_overrides_are_validated_against_fixed_endpoint_capabilities(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(
        display_name="GLM",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    endpoint_catalog = facade.add_endpoint(
        provider_id,
        display_name="Summary",
        model="summary-model",
        context_window=32_000,
        max_output_tokens=2048,
        reasoning=openai_chat_completions_effort_reasoning(
            supported_efforts=("low", "high"),
            default=ReasoningRequest(mode="enabled", effort="low"),
        ),
    )

    endpoint_id = endpoint_catalog.changed_endpoint_id
    assert endpoint_id is not None
    saved = facade.update_compaction_model(
        provider_id=provider_id,
        endpoint_id=endpoint_id,
        max_output_tokens=1024,
        reasoning=ReasoningRequest(mode="enabled", effort="high"),
    )

    assert saved.model.max_output_tokens == 1024
    saved = facade.update_compaction_model(max_output_tokens=4096)
    assert saved.model.max_output_tokens == 4096
    with pytest.raises(ConfigError, match="context_window"):
        facade.update_compaction_model(max_output_tokens=32_000)
    with pytest.raises(ConfigError, match="is not supported"):
        facade.update_compaction_model(reasoning=ReasoningRequest(mode="enabled", effort="medium"))
    assert facade.compaction_config() == saved.model_copy(update={"change": None})


def test_invalid_agent_runtime_update_does_not_change_persisted_state(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    before = facade.agent_runtime_config()

    with pytest.raises(ConfigError, match="invalid Agent runtime config"):
        facade.update_agent_runtime(expected_revision=0, allowed_execution_modes=())

    after = facade.agent_runtime_config()
    assert after == before


def test_agent_runtime_update_exposes_the_complete_spawn_policy(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)

    updated = facade.update_agent_runtime(
        expected_revision=0,
        allowed_agent_id_patterns=("review-*",),
        allowed_model_patterns=("trusted/*",),
        allowed_execution_modes=("async",),
        allow_write=False,
        allow_mcp=False,
    )

    assert updated.revision == 1
    assert updated.spawn_policy.allowed_agent_id_patterns == ("review-*",)
    assert updated.spawn_policy.allowed_model_patterns == ("trusted/*",)
    assert updated.spawn_policy.allowed_execution_modes == ("async",)
    assert updated.spawn_policy.allow_write is False
    assert updated.spawn_policy.allow_mcp is False


@pytest.mark.asyncio
async def test_agent_runtime_config_is_applied_by_local_composition_root(tmp_path) -> None:
    build_local_configuration(tmp_path).update_agent_runtime(
        expected_revision=0,
        allowed_agent_id_patterns=("review-*",),
    )

    async with LocalApplication.build(tmp_path) as application:
        assert application.agents is not None
        assert application.agents.spawn_policy.allowed_agent_id_patterns == ("review-*",)

        handle = await application.supervisor.submit("Freeze the configured Agent catalog.")
        terminal = await application.supervisor.wait(handle)
        assert terminal.status == "completed"
        assert terminal.run_id is not None
        run = application.runtime.store.load_run(handle.session_id, terminal.run_id)
        assert run.agent_catalog is not None
        assert run.agent_catalog.entries == ()


def test_invalid_configuration_mutation_does_not_change_persisted_state(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(
        display_name="GLM",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
    )
    config_path = tmp_path / "config" / "providers.json"
    before = json.loads(config_path.read_text(encoding="utf-8"))

    with pytest.raises(ConfigError):
        assert created.changed_provider_id is not None
        facade.add_endpoint(
            created.changed_provider_id,
            model="model-name",
            context_window=1024,
            max_output_tokens=2048,
        )

    assert json.loads(config_path.read_text(encoding="utf-8")) == before


def test_provider_template_catalog_exposes_deprecated_and_filters_disabled(
    tmp_path,
    monkeypatch,
) -> None:
    import ouro.config.providers.template_store as store_module
    from ouro.config.provider_templates import provider_templates

    facade = build_local_configuration(tmp_path)
    facade.provider_template_catalog()
    template_path = tmp_path / "config" / "provider-templates.json"
    without_mistral = tuple(
        template for template in provider_templates() if template.template_id != "mistral"
    )
    monkeypatch.setattr(store_module, "inline_provider_templates", lambda: without_mistral)

    deprecated = facade.provider_template_catalog()
    mistral = next(
        template for template in deprecated.templates if template.template_id == "mistral"
    )
    assert mistral.deprecated is True
    assert any("no longer in the inline" in notice for notice in deprecated.notices)

    monkeypatch.undo()
    root = json.loads(template_path.read_text(encoding="utf-8"))
    root["templates"]["openai"]["meta"]["enabled"] = False
    template_path.write_text(json.dumps(root), encoding="utf-8")

    catalog = facade.provider_template_catalog()

    listed_ids = [template.template_id for template in catalog.templates]
    assert "openai" not in listed_ids
    mistral = next(template for template in catalog.templates if template.template_id == "mistral")
    assert mistral.deprecated is False


def test_restore_provider_template_returns_inline_view(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    template_path = tmp_path / "config" / "provider-templates.json"
    facade.provider_template_catalog()
    root = json.loads(template_path.read_text(encoding="utf-8"))
    root["templates"]["glm"]["display_name"] = "My GLM"
    template_path.write_text(json.dumps(root), encoding="utf-8")

    view = facade.restore_provider_template("glm")

    assert view.display_name == "Zhipu GLM"
    restored = json.loads(template_path.read_text(encoding="utf-8"))
    assert restored["templates"]["glm"]["display_name"] == "Zhipu GLM"


def test_provider_templates_are_typed_and_apply_provider_endpoint_atomically(
    tmp_path,
) -> None:
    facade = build_local_configuration(tmp_path)
    facade.save_prompt(
        "replacement",
        PromptDraft(text="Keep this section", enabled=True),
        expected_revision=0,
    )

    templates = facade.provider_template_catalog()
    assert [template.template_id for template in templates.templates] == [
        "openai-codex",
        "openai",
        "anthropic",
        "gemini",
        "deepseek",
        "qwen",
        "kimi",
        "glm",
        "grok",
        "mistral",
        "minimax",
        "doubao",
        "cohere",
        "opencode-go",
        "opencode-go-responses",
        "opencode-go-messages",
    ]
    assert facade.provider_template("anthropic").provider_type == "anthropic"
    assert facade.provider_template("anthropic").protocol == "anthropic-messages"
    assert facade.provider_template("kimi").default_endpoint == "kimi-k3.1-pro"
    assert facade.provider_template("kimi").endpoint_count == 3

    configured = facade.add_provider(
        display_name="Google Gemini",
        provider_type="gemini",
        make_default=True,
    )
    provider_id = configured.changed_provider_id
    assert provider_id is not None
    provider = next(item for item in configured.providers if item.provider_id == provider_id)

    assert configured.default_provider_id == provider_id
    assert configured.change is not None
    assert configured.change.action == "created"
    template = facade.provider_template("gemini")
    assert {endpoint.model_id for endpoint in provider.endpoints} == {
        endpoint.model_id for endpoint in template.endpoints
    }
    assert provider.default_endpoint is not None
    assert (
        facade.endpoint(provider_id, provider.default_endpoint).model_id
        == template.default_endpoint
    )
    assert provider.credential.reference == "none"
    assert (
        build_local_configuration(tmp_path).system_prompt().config.system_prompt
        == "Keep this section"
    )


def test_provider_template_reapply_preserves_other_endpoints_and_credential(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(
        display_name="Primary",
        provider_type="openai",
        api_key_env="CUSTOM_OPENAI_KEY",
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    legacy = facade.add_endpoint(provider_id, display_name="Legacy", model="gpt-legacy")
    assert legacy.changed_endpoint_id is not None
    facade.update_provider(provider_id, enabled=False)
    before = facade.provider(provider_id)
    assert before.default_endpoint is not None
    expected_models = {endpoint.endpoint_id: endpoint.model_id for endpoint in before.endpoints}
    expected_models[before.default_endpoint] = "gpt-custom"

    facade.update_provider(provider_id, model="gpt-custom")
    provider = facade.provider(provider_id)

    assert provider.credential.reference == "env:CUSTOM_OPENAI_KEY"
    assert provider.enabled is False
    actual_models = {endpoint.endpoint_id: endpoint.model_id for endpoint in provider.endpoints}
    assert actual_models == expected_models
    assert provider.default_endpoint is not None
    assert facade.endpoint(provider_id, provider.default_endpoint).model_id == "gpt-custom"


def test_provider_update_returns_template_merge_report_and_tracking_state(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(display_name="Primary", provider_type="openai")
    provider_id = created.changed_provider_id
    assert provider_id is not None
    template_path = tmp_path / "config" / "provider-templates.json"
    root = json.loads(template_path.read_text(encoding="utf-8"))
    template = root["templates"]["openai"]
    from_revision = template["revision"]
    template["revision"] = from_revision + 1
    endpoint = next(item for item in template["endpoints"] if item["endpoint_id"] == "gpt-5.6-sol")
    endpoint["context_window"] = 2_000_000
    template_path.write_text(json.dumps(root), encoding="utf-8")

    updated = facade.update_provider(provider_id)
    provider = facade.provider(provider_id)

    assert updated.template_update is not None
    assert updated.template_update.template_id == "openai"
    assert updated.template_update.from_revision == from_revision
    assert updated.template_update.to_revision == from_revision + 1
    assert len(updated.template_update.updated_endpoints) == 1
    assert provider.template_id == "openai"
    assert provider.template_origin == "inline"
    assert provider.template_revision == from_revision + 1
    changed_endpoint_id = updated.template_update.updated_endpoints[0]
    assert facade.endpoint(provider_id, changed_endpoint_id).context_window == 2_000_000


def test_removed_provider_template_rejects_update_without_changing_provider(
    tmp_path,
    monkeypatch,
) -> None:
    import ouro.config.providers.template_store as store_module
    from ouro.config.provider_templates import provider_templates

    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(display_name="Primary", provider_type="openai")
    provider_id = created.changed_provider_id
    assert provider_id is not None
    config_path = tmp_path / "config" / "providers.json"
    before = json.loads(config_path.read_text(encoding="utf-8"))
    without_openai = tuple(
        template for template in provider_templates() if template.template_id != "openai"
    )
    monkeypatch.setattr(store_module, "inline_provider_templates", lambda: without_openai)

    with pytest.raises(ConfigError, match="template was removed"):
        facade.update_provider(provider_id)

    assert json.loads(config_path.read_text(encoding="utf-8")) == before


def test_provider_settings_update_preserves_integrated_endpoint_registry(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(display_name="Primary", provider_type="openai")
    provider_id = created.changed_provider_id
    assert provider_id is not None
    facade.add_endpoint(provider_id, display_name="Private", model="private-model")
    before = facade.provider(provider_id).endpoints

    updated = facade.update_provider_settings(
        provider_id,
        base_url="https://gateway.example.invalid/v1",
        api_key_env="PRIVATE_OPENAI_KEY",
        timeout=45.0,
        enabled=False,
    )
    provider = next(item for item in updated.providers if item.provider_id == provider_id)

    assert provider.base_url == "https://gateway.example.invalid/v1"
    assert provider.credential.reference == "env:PRIVATE_OPENAI_KEY"
    assert provider.timeout == 45.0
    assert provider.enabled is False
    assert provider.endpoints == before
    assert updated.change is not None
    assert updated.change.action == "settings_updated"


def test_provider_settings_reject_disabling_the_default_provider(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(display_name="Primary", provider_type="openai", make_default=True)
    provider_id = created.changed_provider_id
    assert provider_id is not None

    with pytest.raises(ConfigError, match="select another default provider first"):
        facade.update_provider_settings(provider_id, enabled=False)

    assert facade.provider(provider_id).enabled is True


def test_custom_responses_endpoint_preserves_and_clears_prompt_role(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    provider_id = facade.add_provider(
        display_name="Gateway",
        provider_type="custom",
        protocol="openai-responses",
        base_url="https://gateway.example.invalid",
    ).changed_provider_id
    assert provider_id is not None
    endpoint_id = facade.create_endpoint(
        provider_id, model="alias", system_prompt_message_role="developer"
    ).endpoint_id
    facade.update_endpoint(provider_id, endpoint_id, display_name="Renamed")
    assert facade.endpoint(provider_id, endpoint_id).system_prompt_message_role == "developer"
    facade.update_endpoint(provider_id, endpoint_id, system_prompt_message_role=None)
    assert facade.endpoint(provider_id, endpoint_id).system_prompt_message_role is None


def test_using_endpoint_atomically_updates_the_default_provider_route(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    provider_ids: dict[str, str] = {}
    endpoint_ids: dict[str, str] = {}
    for provider_name in ("primary", "secondary"):
        created = facade.add_provider(
            display_name=provider_name.title(),
            provider_type="custom",
            protocol="openai-chat-completions",
            base_url=f"https://{provider_name}.example.invalid/v1",
        )
        provider_id = created.changed_provider_id
        assert provider_id is not None
        provider_ids[provider_name] = provider_id
        endpoint_catalog = facade.add_endpoint(
            provider_id,
            display_name="Chat",
            model=f"{provider_name}-model",
        )
        endpoint_id = endpoint_catalog.changed_endpoint_id
        assert endpoint_id is not None
        endpoint_ids[provider_name] = endpoint_id
    facade.use_provider(provider_ids["primary"])

    endpoints = facade.use_endpoint(provider_ids["secondary"], endpoint_ids["secondary"])
    providers = facade.provider_catalog()

    assert endpoints.default_endpoint == endpoint_ids["secondary"]
    assert endpoints.change is not None
    assert endpoints.change.action == "default_route_changed"
    assert providers.default_provider_id == provider_ids["secondary"]
    assert facade.provider(provider_ids["secondary"]).default is True


def test_using_endpoint_rejects_disabled_provider_without_partial_update(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    primary = facade.add_provider(display_name="Primary", provider_type="openai", make_default=True)
    disabled = facade.add_provider(
        display_name="Disabled",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://disabled.example.invalid/v1",
        enabled=False,
    )
    primary_id = primary.changed_provider_id
    disabled_id = disabled.changed_provider_id
    assert primary_id is not None and disabled_id is not None
    base = facade.add_endpoint(disabled_id, display_name="Base", model="disabled-base")
    chat = facade.add_endpoint(disabled_id, display_name="Chat", model="disabled-model")
    assert base.changed_endpoint_id is not None and chat.changed_endpoint_id is not None
    before = facade.provider_catalog()

    with pytest.raises(ConfigError, match="provider is disabled"):
        facade.use_endpoint(disabled_id, chat.changed_endpoint_id)

    after = facade.provider_catalog()
    assert after.default_provider_id == before.default_provider_id == primary_id
    assert facade.provider(disabled_id).default_endpoint == base.changed_endpoint_id


def test_provider_template_model_override_keeps_generated_endpoint_registry(
    tmp_path,
) -> None:
    facade = build_local_configuration(tmp_path)
    template = facade.provider_template("openai")

    created = facade.add_provider(
        display_name="OpenAI",
        provider_type="openai",
        model="gpt-custom",
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    provider = facade.provider(provider_id)

    assert provider.default_endpoint is not None
    assert provider.default_endpoint.startswith("endpoint_")
    non_default_models = {
        endpoint.model_id
        for endpoint in template.endpoints
        if endpoint.endpoint_id != template.default_endpoint
    }
    assert {endpoint.model_id for endpoint in provider.endpoints} == non_default_models | {
        "gpt-custom"
    }
    assert facade.endpoint(provider_id, provider.default_endpoint).model_id == "gpt-custom"


def test_generated_provider_and_endpoint_ids_avoid_user_configured_collisions(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)

    first = facade.add_provider(display_name="OpenAI", provider_type="openai")
    second = facade.add_provider(display_name="OpenAI", provider_type="openai")
    first_id = first.changed_provider_id
    second_id = second.changed_provider_id
    assert first_id is not None and second_id is not None

    assert first_id != second_id
    assert first_id.startswith("provider_")
    assert second_id.startswith("provider_")
    first_endpoint_ids = {item.endpoint_id for item in facade.provider(first_id).endpoints}
    second_endpoint_ids = {item.endpoint_id for item in facade.provider(second_id).endpoints}
    assert first_endpoint_ids.isdisjoint(second_endpoint_ids)

    root = json.loads((tmp_path / "config" / "providers.json").read_text(encoding="utf-8"))
    provider_items = root["providers"]["items"]
    assert all("provider_id" not in item for item in provider_items.values())
    assert all(
        "endpoint_id" not in endpoint
        for provider in provider_items.values()
        for endpoint in provider["endpoints"].values()
    )


def test_integrated_provider_update_is_detected_from_persisted_type(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(display_name="Primary", provider_type="anthropic")
    provider_id = created.changed_provider_id
    assert provider_id is not None
    facade.update_provider(provider_id, model="claude-custom")

    provider = facade.provider(provider_id)
    assert provider.provider_type == "anthropic"
    assert provider.protocol == "anthropic-messages"
    assert provider.default_endpoint is not None
    assert facade.endpoint(provider_id, provider.default_endpoint).model_id == "claude-custom"


def test_provider_create_and_explicit_replace_keep_internal_identity(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)
    created = facade.add_provider(display_name="Primary", provider_type="anthropic")
    provider_id = created.changed_provider_id
    assert provider_id is not None
    other = facade.add_provider(display_name="Primary", provider_type="openai")
    assert other.changed_provider_id not in {None, provider_id}

    replaced = facade.replace_provider(
        provider_id,
        display_name="Primary OpenAI",
        provider_type="openai",
    )
    provider = next(item for item in replaced.providers if item.provider_id == provider_id)
    assert provider.display_name == "Primary OpenAI"
    assert provider.provider_type == "openai"
    assert provider.protocol == "openai-responses"
    template = facade.provider_template("openai")
    assert {endpoint.model_id for endpoint in provider.endpoints} == {
        endpoint.model_id for endpoint in template.endpoints
    }


def test_skill_queries_and_management_use_application_dtos(tmp_path) -> None:
    skill_dir = tmp_path / "skills" / "echo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: echo\ndescription: Echo guidance\n---\n\nUse echo carefully.\n",
        encoding="utf-8",
    )
    facade = build_local_configuration(tmp_path)

    catalog = facade.skill_catalog()
    loaded = facade.skill("echo")
    disabled = facade.set_skill_enabled("echo", enabled=False)

    assert [skill.name for skill in catalog.skills] == ["echo"]
    assert catalog.skills[0].origin == "ouro"
    assert next(root for root in catalog.roots if root.source_id == "ouro.user").enabled is True
    assert loaded.skill.name == "echo"
    assert "Use echo carefully" in loaded.content
    assert disabled.change.section == "skills"
    assert disabled.change.effective_from == "next_request"
    assert facade.skill_policy().disabled == ["echo"]
    assert facade.skill_catalog().skills == []
    assert facade.skill_catalog(include_disabled=True).skills[0].enabled is False
    assert facade.skill("echo").skill.enabled is False


def test_skill_discovery_policy_updates_application_view(tmp_path) -> None:
    facade = build_local_configuration(tmp_path)

    policy = facade.update_skill_discovery(
        source_updates={"ouro.user": False, "claude.workspace": False}
    )

    assert policy.change is not None
    assert policy.change.effective_from == "next_request"
    assert policy.disabled_sources == ["claude.workspace", "ouro.user"]
    states = {source.source_id: source.enabled for source in policy.sources}
    assert states["ouro.user"] is False
    assert states["ouro.workspace"] is True
    assert states["claude.user"] is True
    assert states["claude.workspace"] is False

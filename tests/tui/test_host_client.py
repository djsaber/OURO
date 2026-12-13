import asyncio
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from ouro.bootstrap import build_configuration
from ouro.config import reasoning_effort_preset
from ouro.kernel.errors import ConfigError
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.usage import UsageReport, UsageSummary
from ouro.skills import loader as skill_loader
from ouro.tui.runtime.client import HostClient, project_usage_system_status
from ouro.tui.runtime.decoders import mcp_options
from ouro.tui.runtime.models import (
    TuiCompactionConfiguration,
    TuiEndpointConfiguration,
    TuiMCPServerConfiguration,
    TuiPluginInstallConfiguration,
    TuiProviderConfiguration,
    TuiSystemStatus,
)


def test_usage_status_projects_cache_totals_and_complete_recent_daily_detail() -> None:
    days = {
        f"2026-08-{day:02d}": UsageSummary(
            requests=day,
            input_tokens=day * 100,
            output_tokens=day * 10,
            cache_read_tokens=day * 25,
            cost_microusd=day * 10_000,
            priced_requests=day,
        )
        for day in range(1, 12)
    }
    summary = UsageReport(
        totals=UsageSummary(
            requests=66,
            input_tokens=6_600,
            output_tokens=660,
            cache_read_tokens=1_650,
        ),
        by_day=days,
    )

    status = project_usage_system_status(TuiSystemStatus(), summary)

    assert status.usage_cache_read_tokens == 1_650
    assert [day.date for day in status.usage_daily] == [
        f"2026-08-{day:02d}" for day in range(2, 12)
    ]
    assert status.usage_daily[-1].request_count == 11
    assert status.usage_daily[-1].input_tokens == 1_100
    assert status.usage_daily[-1].output_tokens == 110
    assert status.usage_daily[-1].cache_read_tokens == 275
    assert status.usage_daily[-1].total_tokens == 1_210


@pytest.mark.asyncio
async def test_host_new_session_reuses_previous_session_workspace(
    window_client, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, two_routes=True),
    )
    selected = tmp_path / "selected"
    selected.mkdir()
    await host.start()

    try:
        assert host.selection.workspace == str(tmp_path.resolve())

        workspace = await host.selection.set_workspace(str(selected))
        status = await host.system_status()
        result = await host.submit("use selected workspace")

        assert workspace == str(selected.resolve())
        assert status.workspace == str(selected.resolve())
        assert status.model_names == ("default-model", "recent-model")
        assert (await host.sessions.session_view(result.run.session_id)).workspace == str(
            selected.resolve()
        )
        with pytest.raises(
            ValueError, match="Start a new conversation to choose a different workspace"
        ):
            await host.selection.set_workspace(str(tmp_path))

        await host.new_session()
        assert host.selection.workspace == str(selected.resolve())

        inherited = await host.submit("reuse selected workspace")
        assert (await host.sessions.session_view(inherited.run.session_id)).workspace == str(
            selected.resolve()
        )
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_rejects_submission_without_configured_model(
    window_client, tmp_path: Path
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
    )
    await host.start()

    try:
        with pytest.raises(ConfigError, match="add a provider and endpoint"):
            await host.submit("draft")
        assert host.selection.session_id is None
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_rejects_missing_or_non_directory_workspace(
    window_client, tmp_path: Path
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, two_routes=True),
    )
    file_path = tmp_path / "file.txt"
    file_path.write_text("not a directory", encoding="utf-8")
    await host.start()

    try:
        with pytest.raises(ValueError, match="does not exist"):
            await host.selection.set_workspace(str(tmp_path / "missing"))
        with pytest.raises(ValueError, match="not a directory"):
            await host.selection.set_workspace(str(file_path))
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_new_session_reuses_previous_session_model(
    window_client,
    tmp_path: Path,
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, two_routes=True),
    )
    await host.start()

    try:
        first = await host.submit("first session")
        assert (
            await host.sessions.session_view(first.run.session_id)
        ).model_route == "local/default"
        assert (first.run.checkpoint or {}).get("model_id") == "default-model"

        await host.select_model("local/recent")
        draft = await host.new_session()

        assert draft.key == "local/recent"

        second = await host.submit("second session")
        assert (
            await host.sessions.session_view(second.run.session_id)
        ).model_route == "local/recent"
        assert (second.run.checkpoint or {}).get("model_id") == "recent-model"
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_new_session_keeps_welcome_model_selection(
    window_client,
    tmp_path: Path,
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, two_routes=True),
    )
    await host.start()

    try:
        await host.new_session()
        await host.select_model("local/recent")

        draft = await host.new_session()
        assert draft.key == "local/recent"

        result = await host.submit("drafted session")
        assert (
            await host.sessions.session_view(result.run.session_id)
        ).model_route == "local/recent"
        assert (result.run.checkpoint or {}).get("model_id") == "recent-model"
    finally:
        await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("damaged_payload", [None, "not valid session json"])
async def test_host_new_session_ignores_unreadable_previous_session(
    window_client,
    tmp_path: Path,
    damaged_payload: str | None,
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, two_routes=True),
    )
    await host.start()

    try:
        result = await host.submit("session that becomes unreadable")
        session_id = result.run.session_id
        import sqlite3
        from contextlib import closing

        from ouro.adapters.sqlite import SQLiteStore

        if damaged_payload is None:
            with SQLiteStore(tmp_path) as store:
                store.ledger.trash_tree(session_id, (session_id,))
        else:
            with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
                db.execute(
                    "UPDATE sessions SET reasoning_json=? WHERE session_id=?",
                    (damaged_payload, session_id),
                )

        draft = await host.new_session()

        assert host.selection.session_id is None
        assert draft.key == "local/default"
        assert host.selection.workspace == str(Path.cwd())
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_deleting_current_session_invalidates_current_pointer(
    window_client,
    tmp_path: Path,
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, two_routes=True),
    )
    await host.start()

    try:
        result = await host.submit("session to delete")
        session_id = result.run.session_id
        await host.sessions.set_session_archived(session_id, archived=True)

        removed = await host.sessions.delete_session(session_id)
        draft = await host.new_session()

        assert removed == (session_id,)
        assert host.selection.session_id is None
        assert draft.key == "local/default"
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_configures_provider_endpoint_through_application_facade(
    window_client,
    tmp_path: Path,
) -> None:
    configuration = build_configuration(tmp_path)
    created = configuration.models.add_provider(
        display_name="Custom",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.invalid/v1",
        api_key="test-key",
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    base_catalog = configuration.models.add_endpoint(
        provider_id,
        display_name="Base",
        model="base-model",
        context_window=100_000,
        max_output_tokens=8_000,
        make_default=True,
    )
    base_id = base_catalog.changed_endpoint_id
    assert base_id is not None
    configuration.models.use_provider(provider_id)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=configuration,
    )
    await host.start()
    draft = TuiEndpointConfiguration(
        display_name="New",
        model_id="new-model",
        context_window=200_000,
        max_output_tokens=16_000,
        supports_tools=True,
        supports_image_input=True,
        reasoning=reasoning_effort_preset("thinking-toggle"),
        request_options={"seed": 7},
    )

    try:
        endpoint = await host.config.add_endpoint(provider_id, draft)
        saved = configuration.models.endpoint(provider_id, endpoint.endpoint_id)

        assert endpoint.endpoint_id.startswith("endpoint_")
        assert saved.model_id == "new-model"
        assert saved.context_window == 200_000
        assert saved.max_output_tokens == 16_000
        assert saved.supports_tools is True
        assert saved.supports_image_input is True
        assert saved.reasoning == reasoning_effort_preset("thinking-toggle")
        assert saved.request_options == {"seed": 7}
        assert f"{provider_id}/{endpoint.endpoint_id}" in {
            model.key for model in await host.config.models()
        }
        duplicate = await host.config.add_endpoint(provider_id, draft)
        assert duplicate.endpoint_id != endpoint.endpoint_id

        changed = await host.config.update_endpoint(
            provider_id,
            endpoint.endpoint_id,
            replace(
                draft,
                model_id="new-model-v2",
                supports_structured_output=True,
                reasoning=reasoning_effort_preset("none"),
                request_options={"seed": 9},
            ),
        )
        assert changed.model_id == "new-model-v2"
        assert changed.supports_structured_output is True
        assert changed.reasoning == reasoning_effort_preset("none")
        assert changed.request_options == {"seed": 9}
        assert (await host.config.use_endpoint(provider_id, endpoint.endpoint_id)).default is True
        with pytest.raises(ConfigError, match="cannot remove the default endpoint"):
            await host.config.remove_endpoint(provider_id, endpoint.endpoint_id)
        await host.config.use_endpoint(provider_id, base_id)
        await host.config.remove_endpoint(provider_id, endpoint.endpoint_id)
        await host.config.remove_endpoint(provider_id, duplicate.endpoint_id)
        endpoints = (await host.config.provider_endpoints(provider_id)).endpoints
        assert {item.endpoint_id for item in endpoints} == {base_id}
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_first_tui_endpoint_does_not_choose_default_provider(
    window_client,
    tmp_path: Path,
) -> None:
    configuration = build_configuration(tmp_path)
    created = configuration.models.add_provider(
        display_name="Custom",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.invalid/v1",
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=configuration,
    )
    await host.start()
    try:
        assert (await host.config.provider_catalog()).default_provider_id is None
        first = await host.config.add_endpoint(
            provider_id,
            TuiEndpointConfiguration(
                display_name="First",
                model_id="first-model",
                context_window=128_000,
                max_output_tokens=8192,
            ),
        )
        catalog = await host.config.provider_catalog()
        assert catalog.default_provider_id is None
        assert catalog.providers[0].default_endpoint == first.endpoint_id

        await host.config.add_endpoint(
            provider_id,
            TuiEndpointConfiguration(
                display_name="Second",
                model_id="second-model",
                context_window=128_000,
                max_output_tokens=8192,
            ),
        )
        catalog = await host.config.provider_catalog()
        assert catalog.default_provider_id is None
        assert catalog.providers[0].default_endpoint == first.endpoint_id
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_configures_preset_and_custom_providers(
    window_client,
    tmp_path: Path,
) -> None:
    configuration = build_configuration(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=configuration,
    )
    await host.start()

    try:
        templates = await host.config.provider_templates()
        assert {item.template_id for item in templates} >= {"openai", "anthropic", "kimi"}
        openai_template = next(item for item in templates if item.template_id == "openai")

        preset = await host.config.add_provider(
            TuiProviderConfiguration(
                display_name="Primary",
                provider_type="openai",
                base_url=None,
                api_path=None,
                api_key=None,
                api_key_env="PRIVATE_OPENAI_KEY",
                timeout=45.0,
                provider_options={"service_tier": "flex"},
                make_default=True,
            )
        )
        assert preset.default is True
        assert preset.endpoint_count == openai_template.endpoint_count
        assert preset.credential.reference == "env:PRIVATE_OPENAI_KEY"
        assert preset.provider_options == {"service_tier": "flex"}
        primary_id = preset.provider_id

        target = next(item for item in preset.endpoints if item.model_id == "gpt-5.6-sol")
        terra = next(item for item in preset.endpoints if item.model_id == "gpt-5.6-terra")
        untouched_reasoning = configuration.models.endpoint(
            primary_id,
            terra.endpoint_id,
        ).reasoning
        overridden = await host.config.update_endpoint(
            primary_id,
            target.endpoint_id,
            TuiEndpointConfiguration(
                display_name=target.display_name,
                model_id=target.model_id,
                context_window=target.context_window,
                max_output_tokens=target.max_output_tokens,
                supports_tools=target.supports_tools,
                supports_image_input=target.supports_image_input,
                supports_streaming=target.supports_streaming,
                supports_structured_output=target.supports_structured_output,
                reasoning=reasoning_effort_preset("none"),
            ),
        )
        assert overridden.reasoning == reasoning_effort_preset("none")
        assert (
            configuration.models.endpoint(
                primary_id,
                terra.endpoint_id,
            ).reasoning
            == untouched_reasoning
        )

        custom = await host.config.add_provider(
            TuiProviderConfiguration(
                display_name="Gateway",
                provider_type="custom",
                protocol="anthropic-messages",
                base_url="https://gateway.example.invalid",
                api_path="/v1/messages",
                api_key=None,
                api_key_env="GATEWAY_KEY",
                timeout=30.0,
                provider_options={"tool_choice": "none", "top_p": 0.8},
            )
        )
        assert custom.endpoint_count == 0
        assert custom.protocol == "anthropic-messages"
        assert custom.provider_options == {"tool_choice": "none", "top_p": 0.8}
        gateway_id = custom.provider_id

        disabled = await host.config.set_provider_enabled(gateway_id, enabled=False)
        assert disabled.enabled is False
        await host.config.remove_provider(gateway_id)
        assert {item.provider_id for item in (await host.config.provider_catalog()).providers} == {
            primary_id
        }
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_rejects_overrides_for_contract_controlled_plugin_tools(tmp_path, window_client):
    client = await window_client(tmp_path)
    package = tmp_path / "controlled"
    package.mkdir()
    (package / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, PluginRegistration, Result, Tool\n"
        "async def run(call): return Result('done')\n"
        "def register(ctx):\n"
        "    tool = Tool('controlled__run', 'Run', run, permission_control='tool')\n"
        "    return PluginRegistration(Capabilities(tools=(tool,)))\n",
        encoding="utf-8",
    )
    await client.publish_plugin(str(package), owner="controlled")
    await client.request("PATCH", "/v1/plugins/controlled", enabled=True)
    configuration = build_configuration(tmp_path)
    host = HostClient(lambda _: None, client=client, configuration=configuration)
    await host.start()
    try:
        with pytest.raises(
            ConfigError, match="Permissions for controlled__run cannot be changed here"
        ):
            await host.config.set_tool_permission("controlled__run", None)
        assert configuration.execution.permission_config().plugins == {}
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_tool_catalog_includes_search_and_todolist_as_host_builtins(
    window_client,
    tmp_path: Path,
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, configured=True),
        configuration=build_configuration(tmp_path),
    )
    await host.start()

    try:
        tools = {item.name: item for item in await host.config.tool_configurations()}
        for name in ("Glob", "Grep", "TodoList"):
            assert tools[name].source == "builtin"
            assert tools[name].plugin_id is None
            assert tools[name].plugin_name is None
    finally:
        await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["list", "show"])
async def test_host_plugin_queries_allow_other_window_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str, window_client
) -> None:
    client = await window_client(tmp_path)
    host = HostClient(lambda _: None, client=client)
    await host.start()
    request = client.request
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_request(*args, **kwargs):
        entered.set()
        await release.wait()
        return await request(*args, **kwargs)

    monkeypatch.setattr(client, "request", held_request)
    try:
        reading = asyncio.create_task(
            host.sessions.plugins() if query == "list" else host.sessions.plugin("agent_context")
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not reading.done()
        release.set()
        assert await reading
    finally:
        release.set()
        await host.close()


@pytest.mark.asyncio
async def test_host_manages_plugins_through_shared_engine(
    window_client,
    tmp_path: Path,
) -> None:
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=build_configuration(tmp_path),
    )
    await host.start()

    try:
        plugins = {item.name: item for item in await host.sessions.plugins()}
        assert plugins["agent_context"].builtin
        assert plugins["agent_context"].status == "active"

        disabled = await host.sessions.plugin_operation("disable", "agent_context")
        assert disabled.status == "disabled"
        assert (await host.sessions.plugin("agent_context")).enabled is False

        enabled = await host.sessions.plugin_operation("enable", "agent_context")
        assert enabled.status == "active"
        detail = await host.sessions.plugin("agent_context")
        assert detail.enabled is True
        assert detail.configuration_supported is False

        with pytest.raises(ValueError, match="plugin source does not exist") as error:
            await host.sessions.install_plugin(
                TuiPluginInstallConfiguration(source=str(tmp_path / "missing-plugin"))
            )
        assert "missing-plugin" in str(error.value)
        assert {item.name for item in await host.sessions.plugins()} == plugins.keys()
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_installs_and_configures_user_plugin(window_client, tmp_path: Path) -> None:
    source = tmp_path / "user-plugin"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "dev.ouro.tui_config"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (source / "plugin.py").write_text(
        "from ouro.sdk.plugins import PluginRegistration\n"
        "def register(context):\n    return PluginRegistration()\n",
        encoding="utf-8",
    )
    (source / "configuration.schema.json").write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {"mode": {"type": "string"}},
                "required": ["mode"],
                "additionalProperties": False,
            }
        ),
        encoding="utf-8",
    )
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=build_configuration(tmp_path),
    )
    await host.start()

    try:
        installed = await host.sessions.install_plugin(
            TuiPluginInstallConfiguration(source=str(source))
        )
        assert installed.plugin_id == "dev.ouro.tui_config"
        installed_detail = await host.sessions.plugin(installed.plugin_id)
        assert installed_detail.configuration_supported is True

        view = await host.sessions.plugin_configuration(installed.plugin_id)
        configured = await host.sessions.configure_plugin(
            view.candidate().model_copy(update={"values": {"mode": "safe"}})
        )
        assert configured.status == "disabled"
        detail = await host.sessions.plugin_configuration(installed.plugin_id)
        assert detail.values == {"mode": "safe"}
        assert detail.credential_refs == {}
        preview = await host.sessions.preview_plugin_configuration(view.candidate())
        assert not preview.valid and preview.issues[0].code == "configuration_conflict"
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_creates_mcp_configuration(window_client, tmp_path: Path) -> None:
    configuration = build_configuration(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, configured=True),
        configuration=configuration,
    )
    await host.start()

    try:
        draft = TuiMCPServerConfiguration(
            server_id=None,
            name="Local server",
            transport="stdio",
            target="python",
            args=["-m", "server"],
            env=None,
            inherit_env=None,
            cwd=None,
            headers=None,
            credential_refs=None,
            enabled=True,
            auto_start=False,
            auto_reconnect=True,
            max_reconnect_attempts=3,
            reconnect_backoff_seconds=0.5,
            timeout_seconds=30.0,
            health_check_interval_seconds=30.0,
            permission_mode="approval",
            tool_effect_overrides=None,
        )

        identity = await host.sessions.save_mcp(draft.server_id, **mcp_options(draft))
        saved = await host.config.mcp_configuration(identity)
        assert saved.server_id
        assert saved.server_id != saved.name
        assert configuration.mcp.mcp_server(saved.server_id) == saved
        assert host.sessions.mcp_servers()[0].server_id == saved.server_id
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_manages_discovered_skill_policy(window_client, tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill.\n---\n\nUse the demo workflow.\n",
        encoding="utf-8",
    )
    configuration = build_configuration(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, configured=True),
        configuration=configuration,
    )
    await host.start()

    try:
        skill = next(
            item for item in (await host.config.skill_catalog()).skills if item.name == "demo"
        )
        assert skill.enabled is True

        await host.config.set_skill_enabled(skill.identity, enabled=False)
        disabled = next(
            item for item in (await host.config.skill_catalog()).skills if item.name == "demo"
        )
        assert disabled.enabled is False
        assert await host.config.skill_invocation_options() == ()

        await host.config.set_skill_enabled(skill.identity, enabled=True)
        assert [item.name for item in await host.config.skill_invocation_options()] == ["demo"]
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_updates_skill_directory_sources_and_live_runtime(
    window_client, tmp_path: Path, user_profile: Path
) -> None:
    ouro_skill = tmp_path / "skills" / "ouro-skill"
    codex_skill = user_profile / ".codex" / "skills" / "codex-skill"
    ouro_skill.mkdir(parents=True)
    codex_skill.mkdir(parents=True)
    (ouro_skill / "SKILL.md").write_text(
        "---\nname: ouro-skill\ndescription: OURO skill.\n---\n",
        encoding="utf-8",
    )
    (codex_skill / "SKILL.md").write_text(
        "---\nname: codex-skill\ndescription: Codex skill.\n---\n",
        encoding="utf-8",
    )
    configuration = build_configuration(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, configured=True),
        configuration=configuration,
    )
    await host.start()

    try:
        default_policy = await host.config.skill_policy()
        assert all(default_policy.domains.values()) and all(default_policy.granularities.values())

        disabled_codex = await host.config.update_skill_discovery(domains={"codex": False})
        assert disabled_codex.domains["codex"] is False
        assert [item.name for item in await host.config.skill_invocation_options()] == [
            "ouro-skill"
        ]

        await host.config.update_skill_discovery(domains={"codex": True})
        assert [item.name for item in await host.config.skill_invocation_options()] == [
            "codex-skill",
            "ouro-skill",
        ]
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_skill_catalog_tracks_live_plugin_skills(window_client, tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "config.json"
    config_path.write_text(
        json.dumps({"skills": {"disabled_granularities": ["global"]}}),
        encoding="utf-8",
    )
    source = tmp_path / "skill-plugin"
    from tests.tui.helpers import _write_skill_plugin

    _write_skill_plugin(source)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=build_configuration(tmp_path),
    )
    await host.start()

    try:
        installed = await host.sessions.install_plugin(
            TuiPluginInstallConfiguration(source=str(source))
        )
        assert installed.plugin_id == "dev.ouro.tui_skill"
        assert "calendar" not in {
            skill.name for skill in (await host.config.skill_catalog()).skills
        }

        assert (
            await host.sessions.plugin_operation("enable", installed.plugin_id)
        ).status == "active"
        enabled_catalog = await host.config.skill_catalog()
        plugin_skill = next(skill for skill in enabled_catalog.skills if skill.name == "calendar")
        assert plugin_skill.source == "plugin"
        assert plugin_skill.origin == "plugin"
        assert plugin_skill.plugin_id == installed.plugin_id
        assert plugin_skill.plugin_name == "TUI Skill"
        assert (await host.system_status()).skill_names == ("calendar",)

        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["skills"] = {"paths": [str(Path(plugin_skill.location).parent.parent)]}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        overlap = (await host.config.skill_catalog()).skills
        assert len(overlap) == 2 and {item.location for item in overlap} == {plugin_skill.location}
        assert len({item.identity for item in overlap}) == 2
        await host.config.set_skill_enabled(plugin_skill.identity, enabled=False)
        assert [
            (item.source, item.enabled)
            for item in (await host.config.skill_catalog()).skills
            if item.identity != plugin_skill.identity
        ] == [("user", True)]

        assert (
            await host.sessions.plugin_operation("disable", installed.plugin_id)
        ).status == "disabled"
        (local,) = (await host.config.skill_catalog()).skills
        assert local.location == plugin_skill.location
        await host.config.set_skill_enabled(local.identity, enabled=False)
        assert (await host.system_status()).skill_names == ()
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_persists_queued_input_consumption_mode(window_client, tmp_path: Path) -> None:
    configuration = build_configuration(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, configured=True),
        configuration=configuration,
    )
    await host.start()

    try:
        queued_inputs = await host.config.queued_input_configuration()
        assert queued_inputs.consumption_mode == "one_by_one"

        queued_inputs = await host.config.update_queued_input_consumption("all_at_once")

        assert queued_inputs.consumption_mode == "all_at_once"
        assert configuration.execution.queued_input_config().consumption_mode == "all_at_once"
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_persists_complete_compaction_options_and_requires_session(
    window_client,
    tmp_path: Path,
) -> None:
    from ouro.config.reasoning import openai_chat_completions_effort_reasoning

    reasoning = openai_chat_completions_effort_reasoning(
        supported_efforts=("low", "high"), default=ReasoningRequest(mode="enabled", effort="low")
    )
    configuration = build_configuration(tmp_path)
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path, configured=True, reasoning=reasoning),
        configuration=configuration,
    )
    await host.start()

    try:
        model = (await host.config.models())[0]
        draft = TuiCompactionConfiguration(
            strategy_id="builtin.llm_summary",
            fallback_strategy_id=None,
            auto_enabled=False,
            trigger_ratio=0.7,
            target_ratio=0.2,
            model_key=model.key,
            temperature=0.1,
            max_output_tokens=1024,
            reasoning=ReasoningRequest(mode="disabled"),
        )
        saved = await host.config.save_compaction_configuration(draft)

        assert saved.policy["auto_enabled"] is False
        assert saved.model.provider_id == model.provider_id
        assert saved.model.endpoint_id == model.endpoint_id
        assert saved.model.reasoning == ReasoningRequest(mode="disabled")
        before = configuration.execution.compaction_config()
        with pytest.raises(ConfigError, match="invalid compaction reasoning override"):
            await host.config.save_compaction_configuration(
                replace(draft, reasoning=ReasoningRequest(mode="enabled", effort="medium"))
            )
        assert configuration.execution.compaction_config() == before
        with pytest.raises(RuntimeError, match="no active session"):
            await host.sessions.compact()
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_resolves_plugin_commands_and_creates_required_session(tmp_path, window_client):
    client = await window_client(tmp_path)
    package = Path(__file__).parents[2] / "examples" / "plugins" / "inprocess-command"
    installed = await client.publish_plugin(str(package))
    await client.request("PATCH", "/v1/plugins/" + installed["name"], enabled=True)
    host = HostClient(lambda _: None, client=client)
    await host.start()
    try:
        result = await host.sessions.execute_plugin_command("hello", "world")
        assert result is not None and result.content == "Hello, world!"
        assert host.selection.session_id is not None
        row = await client.request("GET", "/v1/sessions/" + host.selection.session_id)
        assert row["ui"]["title"] == "world"
    finally:
        await host.close()


async def test_plugin_command_failure_preserves_created_session(tmp_path, window_client):
    client = await window_client(tmp_path)
    package = tmp_path / "command"
    package.mkdir()
    (package / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, Command, PluginRegistration\n"
        "async def fail(session, argument):\n"
        "    raise ValueError('command failed after Session creation')\n"
        "def register(ctx):\n"
        "    cmd = Command('fail', 'Fail', fail)\n"
        "    return PluginRegistration(Capabilities(commands=(cmd,)))\n",
        encoding="utf-8",
    )
    await client.publish_plugin(str(package), owner="command")
    await client.request("PATCH", "/v1/plugins/command", enabled=True)
    host = HostClient(lambda _: None, client=client)
    await host.start()
    try:
        with pytest.raises(ValueError, match="command failed after Session creation"):
            await host.sessions.execute_plugin_command("fail", "preserve identity")
        assert host.selection.session_id is not None
        row = await client.request("GET", "/v1/sessions/" + host.selection.session_id)
        assert row["ui"]["title"] == "preserve identity"
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_submits_plugin_input_batch_as_one_run(tmp_path, window_client):
    client = await window_client(tmp_path)
    package = tmp_path / "batch"
    package.mkdir()
    (package / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, Command, Input, PluginRegistration, Result\n"
        "async def draft(session, argument):\n"
        "    inputs = (Input('create', tag='goal-create'), Input(argument, role='user'))\n"
        "    return Result('submitted', inputs=inputs)\n"
        "def register(ctx):\n"
        "    cmd = Command('draft-goal', 'Draft goal', draft)\n"
        "    return PluginRegistration(Capabilities(commands=(cmd,)))\n",
        encoding="utf-8",
    )
    await client.publish_plugin(str(package), owner="batch")
    await client.request("PATCH", "/v1/plugins/batch", enabled=True)
    host = HostClient(lambda _: None, client=client)
    await host.start()
    try:
        result = await host.sessions.execute_plugin_command("draft-goal", "ship")
        assert result is not None and len(result.run_results) == 1
        assert host.selection.session_id is not None
        page = await client.request(
            "GET", "/v1/sessions/" + host.selection.session_id + "/messages"
        )
        messages = [m for m in page["messages"] if m["input_id"]]
        assert [m["content"] for m in messages] == ["create", "ship"]
        assert [m["role"] for m in messages] == ["harness", "user"]
        assert [m["meta"]["semantic_tag"] for m in messages] == ["goal-create", None]
        assert len({m["input_id"] for m in messages}) == 2
        assert {m["run_id"] for m in messages} == {result.run_results[0].run.run_id}
        assert len({m["meta"]["session_input_batch_id"] for m in messages}) == 1
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_host_configuration_reads_do_not_block_the_event_loop(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration = build_configuration(tmp_path)
    manifest = tmp_path / "skills" / "demo" / "SKILL.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("---\nname: demo\ndescription: Current skill.\n---\n", encoding="utf-8")
    host = HostClient(
        lambda _status: None,
        client=await window_client(tmp_path),
        configuration=configuration,
    )
    await host.start()

    try:
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        reads = []
        parse = skill_loader.read_skill_metadata

        def parse_off_loop(path, **kwargs):
            assert threading.get_ident() != loop_thread
            resumed = threading.Event()
            loop.call_soon_threadsafe(resumed.set)
            assert resumed.wait(timeout=15), "The event loop was blocked during skill discovery"
            reads.append(path)
            return parse(path, **kwargs)

        monkeypatch.setattr(skill_loader, "read_skill_metadata", parse_off_loop)
        catalog = await host.config.skill_catalog()

        assert reads == [manifest]
        assert [item.name for item in catalog.skills] == ["demo"]
    finally:
        await host.close()

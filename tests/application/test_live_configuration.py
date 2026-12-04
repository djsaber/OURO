import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from ouro.application.configuration.live import LiveConfigurationService
from ouro.application.contracts.configuration import CompactionConfigInput, MCPServerConfigInput
from ouro.application.models.catalog import RuntimeAdapterCatalog, available_model
from ouro.core.errors import ConfigError
from ouro.core.provider import ModelMetadata
from ouro.local_application import LocalApplication
from ouro.local_configuration import build_local_configuration


def write_echo_skill(root: Path) -> None:
    skill = root / "echo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: echo\ndescription: Echo guidance\n---\nEcho.\n", encoding="utf-8")


@pytest.mark.parametrize("existing", [False, True])
async def test_configuration_compensates_failed_activation_without_a_host(
    tmp_path: Path,
    existing: bool,
) -> None:
    configuration = build_local_configuration(tmp_path)
    original = (
        configuration.save_mcp_server(
            None,
            MCPServerConfigInput(name="Original", command="python", env={"TOKEN": "secret"}),
        )
        if existing
        else None
    )
    before = configuration.mcp.snapshot().servers
    reconcile = AsyncMock(side_effect=[RuntimeError("activation failed"), None])
    service = LiveConfigurationService(
        configuration,
        mcp_edit_lock=asyncio.Lock(),
        skill_edit_lock=asyncio.Lock(),
        reconcile_mcp=reconcile,
        refresh_skills=AsyncMock(),
        available_skills=AsyncMock(return_value=()),
    )

    with pytest.raises(RuntimeError, match="activation failed"):
        await service.save_mcp_configuration(
            original.server_id if original else None,
            MCPServerConfigInput(name="Changed", command="python"),
        )

    assert configuration.mcp.snapshot().servers == before
    if original:
        restored = reconcile.call_args.args[0]
        assert restored.name == "Original"
        assert restored.env == {"TOKEN": "secret"}


@pytest.mark.parametrize(
    ("existing", "later_name", "expected"),
    [(True, None, "Original"), (True, "Later", "Later"), (False, None, "Changed")],
)
async def test_failed_mcp_activation_preserves_another_writers_save(
    tmp_path, existing, later_name, expected
):
    configuration = build_local_configuration(tmp_path)
    offline = build_local_configuration(tmp_path)
    original = (
        offline.save_mcp_server(None, MCPServerConfigInput(name="Original", command="python"))
        if existing
        else None
    )
    applying = asyncio.Event()
    resume = asyncio.Event()
    applied = []

    async def reconcile(config):
        applied.append(config)
        if len(applied) == 1:
            applying.set()
            await resume.wait()
            raise RuntimeError("activation failed")

    service = LiveConfigurationService(
        configuration,
        mcp_edit_lock=asyncio.Lock(),
        skill_edit_lock=asyncio.Lock(),
        reconcile_mcp=reconcile,
        refresh_skills=AsyncMock(),
        available_skills=AsyncMock(),
    )
    saving = asyncio.create_task(
        service.save_mcp_configuration(
            original.server_id if original else None,
            MCPServerConfigInput(name="Changed", command="python"),
        )
    )
    await applying.wait()
    update = MCPServerConfigInput(timeout_seconds=90)
    if later_name:
        update = update.model_copy(update={"name": later_name})
    try:
        offline.save_mcp_server(applied[0].server_id, update)
    finally:
        resume.set()
    with pytest.raises(RuntimeError, match="activation failed"):
        await saving
    current = offline.mcp.get(applied[0].server_id)
    assert current is not None
    assert current.name == expected
    assert current.timeout_seconds == 90
    assert applied[-1] == current


@pytest.mark.parametrize("cancel_disable", [False, True])
async def test_live_mcp_edits_settle_with_their_runtime(tmp_path, monkeypatch, cancel_disable):
    config = build_local_configuration(tmp_path)
    server = config.save_mcp_server(None, MCPServerConfigInput(name="Local", command="python"))
    app = LocalApplication.build(tmp_path)
    manager = app.mcp.manager
    manager.configure(config.mcp.get(server.server_id))
    stopping, resume = asyncio.Event(), asyncio.Event()
    stop = manager.stop

    async def held_stop(server_id):
        stopping.set()
        await resume.wait()
        return await stop(server_id)

    async def inline(operation, *args):
        return operation(*args)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(manager, "stop", held_stop)
            # Only the connection stop should suspend in this interleaving.
            patch.setattr(asyncio, "to_thread", inline)
            disabling = asyncio.create_task(
                app.configuration_changes(config).set_mcp_enabled(server.server_id, enabled=False)
            )
            await asyncio.wait_for(stopping.wait(), 5)
            if cancel_disable:
                disabling.cancel()
                resume.set()
                with pytest.raises(asyncio.CancelledError):
                    await disabling
            else:
                enabling = asyncio.create_task(
                    app.configuration_changes(config).set_mcp_enabled(
                        server.server_id, enabled=True
                    ),
                    eager_start=True,
                )
                resume.set()
                await asyncio.gather(disabling, enabling)
        saved = config.mcp.get(server.server_id)
        assert saved.enabled == (not cancel_disable)
        assert manager.get(server.server_id).config == saved
    finally:
        resume.set()
        await app.close()


async def test_configuration_compensates_failed_skill_refresh_without_a_host(
    tmp_path: Path,
) -> None:
    configuration = build_local_configuration(tmp_path)
    offline = build_local_configuration(tmp_path)

    async def fail():
        offline.update_skill_discovery(enabled=False, source_updates={"agents.user": False})
        raise RuntimeError("refresh failed")

    service = LiveConfigurationService(
        configuration,
        mcp_edit_lock=asyncio.Lock(),
        skill_edit_lock=asyncio.Lock(),
        reconcile_mcp=AsyncMock(),
        refresh_skills=fail,
        available_skills=AsyncMock(return_value=()),
    )

    with pytest.raises(RuntimeError, match="refresh failed"):
        await service.update_skill_discovery(
            enabled=True, source_updates={"agents.user": True, "ouro.user": False}
        )

    policy = configuration.skill_policy()
    assert not policy.enabled
    assert policy.disabled_sources == ["agents.user"]


@pytest.mark.parametrize(
    "initial,requested", [(True, True), (False, False), (True, False), (False, True)]
)
async def test_failed_skill_toggle_preserves_persisted_policy(tmp_path, initial, requested):
    configuration = build_local_configuration(tmp_path)
    write_echo_skill(tmp_path / "skills")
    configuration.set_skill_enabled("echo", enabled=initial)
    location = str(tmp_path / "skills" / "echo" / "SKILL.md")
    other = str(tmp_path / "skills" / "other" / "SKILL.md")

    async def fail():
        assert configuration.skill("echo").skill.enabled is requested
        configuration.skills.config.exchange_enabled("other", other, enabled=False)
        raise RuntimeError("refresh failed")

    service = LiveConfigurationService(
        configuration,
        mcp_edit_lock=asyncio.Lock(),
        skill_edit_lock=asyncio.Lock(),
        reconcile_mcp=AsyncMock(),
        refresh_skills=fail,
        available_skills=AsyncMock(return_value=()),
    )
    with pytest.raises(RuntimeError, match="refresh failed"):
        await service.set_skill_enabled("echo", enabled=requested)
    assert configuration.skill_policy().enabled_by_location == (
        {other: False} if initial else {location: False, other: False}
    )


async def test_cancelled_skill_edit_finishes_publication(tmp_path):
    configuration = build_local_configuration(tmp_path)
    write_echo_skill(tmp_path / "skills")
    entered, release = asyncio.Event(), asyncio.Event()
    published = asyncio.Event()

    async def refresh():
        entered.set()
        await release.wait()
        published.set()

    service = LiveConfigurationService(
        configuration,
        mcp_edit_lock=asyncio.Lock(),
        skill_edit_lock=asyncio.Lock(),
        reconcile_mcp=AsyncMock(),
        refresh_skills=refresh,
        available_skills=AsyncMock(return_value=()),
    )
    task = asyncio.create_task(service.set_skill_enabled("echo", enabled=False))
    await entered.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert published.is_set()
    assert configuration.skill("echo").skill.enabled is False


async def test_skill_catalog_keeps_the_workspace_bound_at_assembly(tmp_path, monkeypatch):
    workspace, home = tmp_path / "workspace", tmp_path / "home"
    write_echo_skill(workspace / ".agents" / "skills")
    monkeypatch.chdir(workspace)
    config = build_local_configuration(home)
    config.set_skill_enabled("echo", enabled=False)
    async with LocalApplication.build(home) as app:
        monkeypatch.chdir(tmp_path)
        await app.configuration_changes(config).set_skill_enabled("echo", enabled=True)

        assert [entry.name for entry in config.skill_catalog().skills] == ["echo"]
        assert [entry.name for entry in app.runtime.skill_activations.base_skills] == ["echo"]
        assert "echo" in {entry.name for entry in await app.available_skills()}


async def test_live_skill_edits_publish_in_save_order(tmp_path, monkeypatch):
    write_echo_skill(tmp_path / "skills")
    config = build_local_configuration(tmp_path)
    config.set_skill_enabled("echo", enabled=False)
    entered, release = asyncio.Event(), asyncio.Event()
    async with LocalApplication.build(tmp_path) as app:
        refresh = app.refresh_skills

        async def hold_first(skills):
            if not entered.is_set():
                entered.set()
                await release.wait()
            await refresh(skills)

        async def inline(operation, *args, **kwargs):
            return operation(*args, **kwargs)

        monkeypatch.setattr(app, "refresh_skills", hold_first)
        first = asyncio.create_task(
            app.configuration_changes(config).set_skill_enabled("echo", enabled=True)
        )
        await asyncio.wait_for(entered.wait(), 5)
        with monkeypatch.context() as patch:
            # Reach the competing save without waiting on a thread-pool worker.
            patch.setattr(asyncio, "to_thread", inline)
            second = asyncio.create_task(
                app.configuration_changes(config).update_skill_discovery(enabled=False),
                eager_start=True,
            )
            release.set()
            await asyncio.gather(first, second)
        assert not config.skill_policy().enabled
        assert app.runtime.skill_activations.base_skills == ()


@pytest.mark.parametrize("use_default", [False, True])
async def test_compaction_adapter_failure_preserves_persisted_configuration(tmp_path, use_default):
    configuration = build_local_configuration(tmp_path)
    before = configuration.compaction_config()
    service = LiveConfigurationService(
        configuration,
        mcp_edit_lock=asyncio.Lock(),
        skill_edit_lock=asyncio.Lock(),
        reconcile_mcp=AsyncMock(),
        refresh_skills=AsyncMock(),
        available_skills=AsyncMock(return_value=()),
    )
    model = available_model(ModelMetadata(model_id="summary", provider_id="faux"))
    models = Mock(spec=RuntimeAdapterCatalog)
    models.resolve.return_value = model
    models.configured_default_model.return_value = model
    failure = ConfigError("model adapter unavailable")
    models.adapter_for.side_effect = failure
    draft = CompactionConfigInput(
        strategy_id="builtin.llm_summary",
        auto_enabled=False,
        trigger_ratio=0.7,
        target_ratio=0.2,
        use_default_model=use_default,
        provider_id=None if use_default else model.provider_id,
        endpoint_id=None if use_default else model.endpoint_id,
    )

    with pytest.raises(ConfigError, match="model adapter unavailable") as caught:
        await service.save_compaction(draft, models=models)

    assert caught.value is failure
    assert configuration.compaction_config() == before

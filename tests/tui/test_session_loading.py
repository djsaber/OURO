from pathlib import Path

import pytest

from ouro.bootstrap import build_configuration
from ouro.config import ProviderConfigManager
from ouro.kernel.errors import ConfigError
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.client import HostClient
from ouro.tui.runtime.decoders import read_metrics
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import ActivityIndicator, StatusLine
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    run_conversation,
    run_ready_app,
    visible_label,
    wait_for_history_render,
    wait_for_menu_action,
    wait_for_screen,
    wait_until,
)


@pytest.mark.parametrize("with_history", [False, True])
async def test_unavailable_session_model_can_be_replaced(
    tmp_path: Path, window_client, with_history: bool
) -> None:
    client = await window_client(tmp_path, two_routes=True)
    host = HostClient(client=client)
    await host.start()
    try:
        await host.select_model("local/recent")
        if with_history:
            result = await host.submit("Saved conversation")
            session = await host.sessions.session_view(result.run.session_id)
        else:
            saved = await client.request(
                "POST", "/v1/sessions", title="Empty conversation", model_route="local/recent"
            )
            session = await host.sessions.session_view(saved["meta"]["session_id"])
        ProviderConfigManager(tmp_path).remove_endpoint("local", "recent")
        await host.load_session(session.session_id)

        with pytest.raises(ConfigError):
            await host.select_model("missing/route")
        assert (await host.sessions.session_view(session.session_id)).model_route == (
            "local/recent"
        )

        selected = await host.select_model("local/default")
        result = await host.submit("Continue conversation")
        assert selected.key == "local/default"
        assert result.run.session_id == session.session_id
        assert result.run.status == "completed"
        assert (
            await host.sessions.session_view(result.run.session_id)
        ).model_route == "local/default"
    finally:
        await host.close()


@pytest.mark.parametrize("entry", ["resume", "picker"])
async def test_tui_restores_history_and_observation_without_the_old_model(
    tmp_path: Path, window_client, entry: str
) -> None:
    client = await window_client(tmp_path, two_routes=True)
    session_id = await run_conversation(client, "Saved conversation", model_route="local/recent")
    status = (await client.request("GET", f"/v1/sessions/{session_id}/context"))["context_status"]
    durable = read_metrics(status["metrics"])
    ProviderConfigManager(tmp_path).remove_endpoint("local", "recent")
    app = OuroTuiApp(
        client=client,
        resume_session_id=session_id if entry == "resume" else None,
    )
    async with run_ready_app(app, size=(100, 32)) as pilot:
        if entry == "picker":
            await pilot.press("ctrl+o")
            await wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
            menu = app.screen
            assert isinstance(menu, ChoiceScreen)
            await pilot.press("enter")
            await wait_for_menu_action(pilot, menu)
        await wait_for_history_render(pilot)
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.client.selection.session_id == session_id
        assert app.state.session.projection is not None
        assert app.query_one(StatusLine).used == durable.estimated_input_tokens
        assert app.query_one(Composer).disabled is False
        history = app.query_one(ConversationHistory)
        assert history.buffer.user_turns == ("Saved conversation",)
        assert "Saved conversation" in history.rendered_text
        assert "Hello from OURO" in history.rendered_text
        assert app.query_one(ConversationView).showing_welcome is False
        assert app.state.status.reasoning is None

        observation = await app.client.observe_session(session_id)
        try:
            assert observation.loaded.snapshot.messages
            assert observation.loaded.snapshot.context_status is not None
            assert observation.loaded.snapshot.context_status.metrics == durable
            assert observation.loaded.snapshot.session.model_route == "local/recent"
        finally:
            observation.subscription.close()

        await app.workspace.models.select_model("local/default")
        await wait_until(
            lambda: (
                app.state.status.reasoning is not None
                and app.state.status.reasoning.model.key == "local/default"
            ),
            pilot,
            description="replacement model status",
        )
        assert "default-model" in visible_label(app.query_one(ActivityIndicator))
        assert app.state.status.reasoning is not None
        assert (await app.client.sessions.session_view(session_id)).model_route == ("local/default")


@pytest.mark.parametrize("change", ["endpoint_removed", "provider_removed", "provider_disabled"])
async def test_configured_route_changes_do_not_block_session_loading(
    tmp_path: Path, window_client, change: str
) -> None:
    configuration = build_configuration(tmp_path)
    original = configuration.models.add_provider(
        display_name="Local fixture",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://fixture.invalid/v1",
    )
    assert original.changed_provider_id is not None
    configuration.models.create_endpoint(
        original.changed_provider_id, display_name="Local", model_id="local-model"
    )
    configuration.models.use_provider(original.changed_provider_id)
    client = await window_client(tmp_path)
    host = HostClient(client=client)
    await host.start()
    try:
        result = await host.submit("Saved conversation")
        status = (await client.request("GET", f"/v1/sessions/{result.run.session_id}/context"))[
            "context_status"
        ]
        original_route = (await host.sessions.session_view(result.run.session_id)).model_route
        created = configuration.models.add_provider(
            display_name="Remote",
            provider_type="custom",
            protocol="openai-chat-completions",
            base_url="https://example.invalid/v1",
            api_key="test-key",
        )
        provider_id = created.changed_provider_id
        assert provider_id is not None
        endpoints = configuration.models.create_endpoint(
            provider_id, display_name="Chat", model_id="test-model"
        )
        endpoint_id = endpoints.endpoint_id
        assert endpoint_id is not None
        route = f"{provider_id}/{endpoint_id}"
        await host.select_model(route)
        if change == "endpoint_removed":
            configuration.models.remove_endpoint(provider_id, endpoint_id)
        elif change == "provider_removed":
            configuration.models.remove_provider(provider_id)
        else:
            configuration.models.update_provider(provider_id, enabled=False)

        loaded = await host.load_session(result.run.session_id)
        assert loaded.snapshot.messages
        assert loaded.snapshot.session.model_route == route
        assert loaded.snapshot.context_status is not None
        assert loaded.snapshot.context_status.metrics == read_metrics(status["metrics"])
        with pytest.raises(ConfigError):
            await host.select_model(route)
        assert original_route is not None
        await host.select_model(original_route)
        continued = await host.submit("Continue after configuration change")
        assert continued.run.status == "completed"
        assert continued.run.session_id == result.run.session_id
    finally:
        await host.close()

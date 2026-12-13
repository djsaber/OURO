from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Static

from ouro.bootstrap import build_configuration
from ouro.config import reasoning_effort_preset
from ouro.config.provider_templates import get_provider_template
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TuiEndpointConfiguration, TuiProviderConfiguration
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workflows.endpoint_form import EndpointConfigurationScreen
from ouro.tui.workflows.provider_forms import ProviderConfigurationScreen, ProviderSetupProfile
from ouro.tui.workspace.composer.input import Composer
from tests.tui.helpers import choose_menu, current_menu, run_ready_app, visible_label
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_until as _wait_until


def test_endpoint_history_field_is_independent_of_generation_editor(tmp_path):
    configuration = build_configuration(tmp_path)
    provider_id = configuration.models.add_provider(
        display_name="Gateway",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test",
    ).changed_provider_id
    endpoint_id = configuration.models.add_endpoint(
        provider_id, model="model", reasoning_text_field="reasoning"
    ).changed_endpoint_id
    screen = EndpointConfigurationScreen(
        configuration.models.provider(provider_id),
        configuration.models.endpoint(provider_id, endpoint_id),
    )
    screen.values["endpoint-reasoning-config"] = reasoning_effort_preset(
        "thinking-toggle"
    ).model_dump_json()
    assert screen.draft().reasoning_text_field == "reasoning"
    screen.values["endpoint-reasoning-field"] = ""
    assert screen.draft().reasoning_text_field is None
    field_choice = next(c for c in screen.rows() if c.value == "endpoint-reasoning-field")
    assert field_choice.trailing == "None"
    screen.values["endpoint-reasoning-field"] = "unknown"
    with pytest.raises(ValueError, match="History reasoning field"):
        screen.draft()


@pytest.mark.asyncio
async def test_endpoint_configuration_screen_is_provider_scoped_and_validates_draft(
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
    provider = configuration.models.provider(provider_id)
    app = OuroTuiApp(client=await window_client(tmp_path))
    results: list[object] = []

    async with run_ready_app(app, size=(80, 24)) as pilot:
        await pilot.pause()
        screen = EndpointConfigurationScreen(provider)
        app.push_screen(screen, callback=results.append)
        await pilot.pause()

        assert isinstance(screen, EditableChoiceScreen)
        assert not screen.query_one("#choice-filter", Input).display
        assert screen.toggles["endpoint-inline-system-messages"] is False
        assert screen.toggles["endpoint-tools"] is True
        assert screen.toggles["endpoint-audio-input"] is False
        assert screen.toggles["endpoint-video-input"] is False
        assert screen.toggles["endpoint-structured-output"] is True
        assert screen.values["endpoint-context-window"] == "1000000"
        assert screen.values["endpoint-max-output"] == ""

        options = screen.query_one("#choice-list", OptionList)
        for field_id, value in (
            ("endpoint-display-name", "New endpoint"),
            ("endpoint-model-id", "provider-model"),
            ("endpoint-context-window", "100"),
            ("endpoint-max-output", "200"),
        ):
            options.highlighted = options.get_option_index(field_id)
            options.focus()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("ctrl+u", *value, "enter")
            await pilot.pause()

        assert results == []
        assert options.get_option("endpoint-save").disabled is True
        save_choice = next(choice for choice in screen._choices if choice.value == "endpoint-save")
        assert "must be lower than" in save_choice.trailing

        options.highlighted = options.get_option_index("endpoint-max-output")
        options.focus()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("ctrl+u", *"50", "enter")
        await pilot.pause()

        options.highlighted = options.get_option_index("endpoint-image-input")
        options.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert screen.toggles["endpoint-image-input"] is True
        options.highlighted = options.get_option_index("endpoint-inline-system-messages")
        await pilot.press("enter")
        await pilot.pause()
        assert screen.draft().supports_inline_system_messages is True
        assert screen.toggles["endpoint-streaming"] is True

        for invalid, error in (
            ("[]", "JSON object"),
            ('{"capability":{"undeclared_field":null}}', "undeclared_field"),
        ):
            screen.values["endpoint-reasoning-config"] = invalid
            screen._choices = screen.rows()
            screen._refresh_options(needle="", preferred_value="endpoint-reasoning-config")
            assert options.get_option("endpoint-save").disabled is True
            save_choice = next(
                choice for choice in screen._choices if choice.value == "endpoint-save"
            )
            assert error in save_choice.trailing

        options.highlighted = options.get_option_index("endpoint-reasoning-effort")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="EFFORT")
        preset_options = app.screen.query_one("#choice-list", OptionList)
        assert preset_options.get_option("anthropic-messages-adaptive-effort").disabled is False
        adaptive = next(
            choice
            for choice in current_menu(app)._choices
            if choice.value == "anthropic-messages-adaptive-effort"
        )
        assert "5 efforts" in adaptive.trailing
        preset_options.highlighted = preset_options.get_option_index("thinking-toggle")
        preset_options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, EndpointConfigurationScreen, title="ADD ENDPOINT")
        assert screen._reasoning_effort_preset_name() == "thinking-toggle"
        assert screen.draft().reasoning == reasoning_effort_preset("thinking-toggle")
        assert options.get_option("endpoint-save").disabled is False

        screen.values["endpoint-reasoning-config"] = (
            '{"capability":{"activation":"toggle","default":{"mode":"enabled"}},'
            '"profile":{"name":"vendor-thinking","effort":'
            '{"enabled":{"thinking":true},"disabled":{"thinking":false}}}}'
        )
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="endpoint-reasoning-config")
        assert screen._reasoning_effort_preset_name() is None
        assert options.get_option("endpoint-save").disabled is False

        screen.values["endpoint-request-options"] = '{"thinking":true}'
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="endpoint-request-options")
        assert options.get_option("endpoint-save").disabled is True
        save_choice = next(choice for choice in screen._choices if choice.value == "endpoint-save")
        assert "reasoning-owned fields: thinking" in save_choice.trailing

        screen.values["endpoint-request-options"] = "[]"
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="endpoint-request-options")
        assert options.get_option("endpoint-save").disabled is True
        save_choice = next(choice for choice in screen._choices if choice.value == "endpoint-save")
        assert "JSON object" in save_choice.trailing

        screen.values["endpoint-request-options"] = '{"seed":7}'
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="endpoint-save")
        assert options.get_option("endpoint-save").disabled is False

        options.highlighted = options.get_option_index("endpoint-save")
        await pilot.press("enter")
        await pilot.pause()

        assert len(results) == 1
        draft = results[0]
        assert isinstance(draft, TuiEndpointConfiguration)
        assert draft.display_name == "New endpoint"
        assert draft.model_id == "provider-model"
        assert draft.context_window == 100
        assert draft.max_output_tokens == 50
        assert draft.supports_tools is True
        assert draft.supports_image_input is True
        assert draft.supports_audio_input is False
        assert draft.supports_video_input is False
        assert draft.supports_streaming is True
        assert draft.supports_structured_output is True
        assert draft.reasoning is not None
        assert draft.reasoning.profile is not None
        assert draft.reasoning.profile.name == "vendor-thinking"
        assert draft.request_options == {"seed": 7}

        saved = await app.client.config.add_endpoint(provider_id, draft)
        edit = EndpointConfigurationScreen(provider, saved)
        app.push_screen(edit)
        await pilot.pause()
        edit._refresh_options(needle="", preferred_value="endpoint-max-output")
        edit.query_one("#choice-list", OptionList).focus()
        await pilot.press("enter", "ctrl+u", "enter")
        await pilot.pause()
        cleared = await app.client.config.update_endpoint(
            provider_id, saved.endpoint_id, edit.draft()
        )
        assert cleared.max_output_tokens is None
        assert cleared.reasoning == saved.reasoning
        assert cleared.request_options == saved.request_options
        reopened = EndpointConfigurationScreen(
            provider, configuration.models.endpoint(provider_id, saved.endpoint_id)
        )
        output_choice = next(c for c in reopened._choices if c.value == "endpoint-max-output")
        assert output_choice.label == "Max output tokens"
        assert output_choice.trailing == "Optional"
        assert output_choice.edit_placeholder == ""


@pytest.mark.asyncio
async def test_actions_opens_provider_scoped_endpoint_configuration(
    window_client, tmp_path: Path
) -> None:
    configuration = build_configuration(tmp_path)
    configuration.models.add_provider(
        display_name="Zulu",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://zulu.example.invalid/v1",
    )
    configuration.models.add_provider(
        display_name="Custom",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.invalid/v1",
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "+ endpoint", title="ADD ENDPOINT • PROVIDER")
        assert visible_label(app.screen.query_one("#choice-title", Static)) == (
            "ADD ENDPOINT • PROVIDER"
        )
        assert [choice.label for choice in current_menu(app)._choices] == ["Custom", "Zulu"]

        await pilot.press("enter")
        await _wait_for_screen(app, EndpointConfigurationScreen, title="ADD ENDPOINT")

        assert isinstance(app.screen, EndpointConfigurationScreen)
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_empty_model_catalog_opens_provider_setup_without_sending(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        assert "faux" not in visible_label(app.query_one(ActivityIndicator)).casefold()
        composer = app.query_one(Composer)
        composer.load_text("Keep this draft")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="ADD PROVIDER")

        assert app.client.selection.session_id is None
        assert composer.text == "Keep this draft"


@pytest.mark.asyncio
async def test_add_provider_flow_integrates_presets_and_custom_profiles(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "+ provider", title="ADD PROVIDER")

        assert {"Ready to use", "Custom connection"} == {
            choice.group for choice in current_menu(app)._choices
        }
        assert {
            "Google Gemini",
            "OpenAI Chat Completions",
            "OpenAI Responses",
            "Anthropic Messages",
        } <= {choice.label for choice in current_menu(app)._choices}
        ready_labels = [
            choice.label for choice in current_menu(app)._choices if choice.group == "Ready to use"
        ]
        custom_labels = [
            choice.label
            for choice in current_menu(app)._choices
            if choice.group == "Custom connection"
        ]
        assert ready_labels == sorted(ready_labels, key=str.casefold)
        assert custom_labels == [
            "Anthropic Messages",
            "OpenAI Chat Completions",
            "OpenAI Responses",
        ]

        app.screen.query_one("#choice-filter", Input).value = "Google Gemini"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ProviderConfigurationScreen, title="ADD PROVIDER")
        assert isinstance(app.screen, ProviderConfigurationScreen)

        app.screen.values["provider-display-name"] = "Gemini Work"
        current_menu(app)._choices = app.screen.rows()
        app.screen._refresh_options(needle="", preferred_value="provider-save")
        app.screen.query_one("#choice-list", OptionList).focus()
        await pilot.press("enter")
        await _wait_until(
            lambda: any(
                provider.display_name == "Gemini Work"
                for provider in build_configuration(tmp_path).models.provider_catalog().providers
            ),
            pilot,
            description="saved provider",
        )
        provider = next(
            item
            for item in build_configuration(tmp_path).models.provider_catalog().providers
            if item.display_name == "Gemini Work"
        )
        assert provider.provider_type == "gemini"
        template = get_provider_template("gemini")
        assert provider.endpoint_count == len(template.endpoints)
        assert {endpoint.model_id for endpoint in provider.endpoints} == {
            endpoint.model_id for endpoint in template.endpoints
        }

        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        app.screen.query_one("#choice-filter", Input).value = "Manage providers"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="PROVIDERS")
        app.screen.query_one("#choice-filter", Input).value = "+"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="ADD PROVIDER")
        app.screen.query_one("#choice-filter", Input).value = "Anthropic Messages"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ProviderConfigurationScreen, title="ADD PROVIDER")

        assert isinstance(app.screen, ProviderConfigurationScreen)
        assert app.screen.values["provider-base-url"] == ""
        assert app.screen.values["provider-api-path"] == "/v1/messages"
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_provider_configuration_uses_shared_grouped_inline_menu(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = ProviderSetupProfile(
        provider_type="custom",
        protocol="openai-chat-completions",
        display_name="Gateway",
        description="Test gateway",
        base_url="https://gateway.example.invalid/v1",
        api_path="/chat/completions",
        credential_env="GATEWAY_API_KEY",
        endpoint_count=0,
        preset=False,
    )
    app = OuroTuiApp(client=await window_client(tmp_path))
    results: list[object] = []

    async with run_ready_app(app, size=(80, 24)) as pilot:
        await pilot.pause()
        screen = ProviderConfigurationScreen(profile)
        app.push_screen(screen, callback=results.append)
        await pilot.pause()

        assert isinstance(screen, EditableChoiceScreen)
        assert not screen.query_one("#choice-filter", Input).display
        options = screen.query_one("#choice-list", OptionList)
        assert [(choice.value, choice.group) for choice in screen._choices] == [
            ("provider-credential", "BASIC"),
            ("provider-base-url", "BASIC"),
            ("provider-display-name", "BASIC"),
            ("provider-api-path", "ADVANCED"),
            ("provider-timeout", "ADVANCED"),
            ("provider-headers", "ADVANCED"),
            ("provider-options", "ADVANCED"),
            ("provider-save", "ACTIONS"),
        ]
        assert screen.values["provider-api-key-env"] == ""
        assert next(c for c in screen._choices if c.value == "provider-credential").trailing == ""
        assert screen.values["provider-base-url"] == "https://gateway.example.invalid/v1"
        assert screen.values["provider-api-path"] == "/chat/completions"
        assert screen.values["provider-timeout"] == "60.0"
        assert screen.values["provider-options"] == "{}"

        options.highlighted = options.get_option_index("provider-credential")
        options.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen
        assert screen.credential is not None and screen.credential.source == "inline"
        await pilot.press(*"pre", "left")
        monkeypatch.setattr(
            "ouro.tui.ui.editors.read_system_clipboard",
            lambda: "pasted\non two lines",
        )
        await pilot.click(options, offset=(8, 1), button=3)
        await pilot.pause()
        assert screen.editor.text == "prpasted on two linese"
        assert "pasted" not in str(options.get_option("provider-credential").prompt)
        await pilot.press("enter")
        await pilot.pause()
        assert screen.values["provider-api-key"] == "prpasted on two linese"
        assert screen.values["provider-api-key-env"] == ""

        screen.values["provider-base-url"] = ""
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="provider-base-url")
        assert options.get_option("provider-save").disabled is True

        screen.values["provider-base-url"] = "https://gateway.invalid/v1"
        screen.values["provider-options"] = "[]"
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="provider-options")
        assert options.get_option("provider-save").disabled is True

        screen.values["provider-options"] = '{"tool_choice":"none","top_p":0.8}'
        screen._choices = screen.rows()
        screen._refresh_options(needle="", preferred_value="provider-save")
        assert options.get_option("provider-save").disabled is False
        await pilot.press("enter")
        await pilot.pause()

        assert len(results) == 1
        draft = results[0]
        assert isinstance(draft, TuiProviderConfiguration)
        assert draft.api_key == "prpasted on two linese"
        assert draft.api_key_env is None
        assert draft.enabled is True
        assert draft.provider_options == {"tool_choice": "none", "top_p": 0.8}


def test_provider_editors_preserve_redacted_request_options_when_unchanged(
    tmp_path: Path,
) -> None:
    configuration = build_configuration(tmp_path)
    created = configuration.models.add_provider(
        display_name="Gateway",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://gateway.example.invalid/v1",
        provider_options={"api_key": "request-secret", "top_p": 0.8},
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    endpoints = configuration.models.add_endpoint(
        provider_id,
        display_name="Chat",
        model="gateway-model",
        request_options={"nested": {"password": "endpoint-secret"}, "seed": 7},
    )
    endpoint_id = endpoints.changed_endpoint_id
    assert endpoint_id is not None
    provider = configuration.models.provider(provider_id)
    endpoint = configuration.models.endpoint(provider_id, endpoint_id)
    profile = ProviderSetupProfile(
        provider_type="custom",
        protocol="openai-chat-completions",
        display_name="Gateway",
        description="Test gateway",
        base_url="https://gateway.example.invalid/v1",
        api_path="/chat/completions",
        credential_env=None,
        endpoint_count=1,
        preset=False,
    )

    provider_draft = ProviderConfigurationScreen(profile, provider).draft()
    endpoint_draft = EndpointConfigurationScreen(provider, endpoint).draft()

    assert provider.provider_options == {"api_key": "***", "top_p": 0.8}
    assert endpoint.request_options == {"nested": {"password": "***"}, "seed": 7}
    assert provider_draft.provider_options is None
    assert endpoint_draft.reasoning is None
    assert endpoint_draft.request_options is None


@pytest.mark.asyncio
async def test_provider_configuration_preserves_existing_enabled_state(
    window_client,
    tmp_path: Path,
) -> None:
    configuration = build_configuration(tmp_path)
    created = configuration.models.add_provider(
        display_name="Disabled Gateway",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://gateway.example.invalid/v1",
        enabled=False,
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    profile = ProviderSetupProfile(
        provider_type="custom",
        protocol="openai-chat-completions",
        display_name="OpenAI Chat Completions",
        description="Test gateway",
        base_url="",
        api_path="/chat/completions",
        credential_env=None,
        endpoint_count=0,
        preset=False,
    )
    app = OuroTuiApp(client=await window_client(tmp_path))
    results: list[object] = []

    async with run_ready_app(app, size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(
            ProviderConfigurationScreen(
                profile,
                existing=configuration.models.provider(provider_id),
            ),
            callback=results.append,
        )
        await pilot.pause()

        actions = app.screen.query_one("#choice-list", OptionList)
        action_ids = [
            str(option.id)
            for index in range(actions.option_count)
            if (option := actions.get_option_at_index(index)).id is not None
            and str(option.id).startswith("provider-save")
        ]
        assert action_ids == ["provider-save"]
        actions.highlighted = actions.get_option_index("provider-save")
        actions.focus()
        await pilot.press("enter")
        await pilot.pause()

        assert len(results) == 1
        draft = results[0]
        assert isinstance(draft, TuiProviderConfiguration)
        assert draft.enabled is False

import json
from dataclasses import replace

import pytest
from textual.widgets import OptionList

from ouro.bootstrap import build_configuration
from ouro.config import EndpointReasoningConfig, reasoning_effort_preset, reasoning_summary_preset
from ouro.kernel.errors import ConfigError
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.endpoint_form import EndpointConfigurationScreen
from ouro.tui.workflows.provider_forms import (
    CUSTOM_PROVIDER_PROFILES,
    ProviderConfigurationScreen,
    ProviderSetupProfile,
    profile_for_provider,
)
from tests.tui.helpers import (
    choose_menu,
    run_ready_app,
    wait_for_menu_action,
    wait_for_screen,
    wait_until,
)


async def test_endpoint_media_toggles_use_shared_configuration_validation(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    facade = build_configuration(tmp_path)
    provider_id = facade.models.add_provider(
        display_name="Media",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://media.test",
    ).changed_provider_id
    async with run_ready_app(app) as pilot:
        screen = EndpointConfigurationScreen(facade.models.provider(provider_id))
        app.push_screen(screen)
        await pilot.pause()
        choices = {choice.value: choice for choice in screen._choices}
        for kind in ("image", "audio", "video"):
            choice = choices[f"endpoint-{kind}-input"]
            assert choice.label == f"{kind.title()} input"
            assert choice.enabled_state is False
            assert not choice.disabled
        await screen._save_field("endpoint-model-id", "av")
        await select_choice(app, pilot, "endpoint-audio-input")
        await select_choice(app, pilot, "endpoint-video-input")
        choices = {choice.value: choice for choice in screen._choices}
        assert choices["endpoint-audio-input"].enabled_state is True
        assert choices["endpoint-video-input"].enabled_state is True
        assert choices["endpoint-image-input"].enabled_state is False
        saved = await app.client.config.add_endpoint(provider_id, screen.draft())
        assert (
            saved.supports_audio_input
            and saved.supports_video_input
            and not saved.supports_image_input
        )
        editor = EndpointConfigurationScreen(facade.models.provider(provider_id), saved)
        assert editor.draft().supports_audio_input and editor.draft().supports_video_input

        responses_id = facade.models.add_provider(
            display_name="Images",
            provider_type="custom",
            protocol="openai-responses",
            base_url="https://images.test",
        ).changed_provider_id
        other = EndpointConfigurationScreen(facade.models.provider(responses_id))
        other.values["endpoint-model-id"] = "image-only"
        other.toggles["endpoint-audio-input"] = True
        save = next(choice for choice in other.rows() if choice.value == "endpoint-save")
        assert save.disabled and "does not support audio input" in save.trailing


async def test_header_editor_preserves_secrets_and_explicitly_replaces_or_clears(
    window_client, tmp_path
):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    facade = build_configuration(tmp_path)
    created = facade.models.add_provider(
        display_name="Gateway",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://model.test",
        headers={"X-Secret": {"source": "literal", "value": "private-value"}},
    )
    async with run_ready_app(app, size=(100, 34)) as pilot:
        provider_id = created.changed_provider_id
        assert provider_id is not None
        provider = facade.models.provider(provider_id)
        profile = profile_for_provider(provider, await app.client.config.provider_templates())
        screen = ProviderConfigurationScreen(profile, provider)
        app.push_screen(screen)
        await pilot.pause()
        assert screen.values["provider-headers"] == ""
        assert screen.draft().headers is None
        await app.client.config.update_provider(provider_id, replace(screen.draft(), timeout=17))
        from ouro.config import ProviderConfigManager

        configs = ProviderConfigManager(tmp_path)
        configured = configs.get_provider(provider_id)
        assert configured is not None
        assert configured.headers["x-secret"].value == "private-value"
        await select_choice(app, pilot, "provider-headers")
        text = '{"X-Model":{"source":"context","key":"model.id"}}'
        await pilot.press(*text, "enter")
        await pilot.pause()
        await app.client.config.update_provider(provider_id, screen.draft())
        configured = configs.get_provider(provider_id)
        assert configured is not None
        assert set(configured.headers) == {"x-model"}
        await screen._save_field("provider-headers", "{}")
        await app.client.config.update_provider(provider_id, screen.draft())
        configured = configs.get_provider(provider_id)
        assert configured is not None and configured.headers == {}
        choices = await screen._save_field(
            "provider-headers", '{"X":{"source":"context","key":"unknown"}}'
        )
        save = next(choice for choice in choices if choice.value == "provider-save")
        assert save.disabled and save.trailing


async def select_choice(app, pilot, value, *, title=None):
    options = app.screen.query_one("#choice-list", OptionList)
    options.highlighted = options.get_option_index(value)
    options.focus()
    await pilot.press("enter")
    if title is not None:
        await wait_for_screen(app, ChoiceScreen, title=title)
    else:
        await pilot.pause()


@pytest.mark.parametrize(
    ("protocol", "preset", "summary_preset", "summaries"),
    [
        (
            "openai-responses",
            "openai-responses-effort",
            "openai-responses",
            ("auto", "concise", "detailed"),
        ),
        (
            "anthropic-messages",
            "anthropic-messages-adaptive-effort",
            "anthropic-messages",
            ("summarized", "omitted"),
        ),
    ],
)
async def test_endpoint_reasoning_presets_sync_settings_and_can_be_saved(
    window_client, tmp_path, protocol, preset, summary_preset, summaries
):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    facade = build_configuration(tmp_path)
    created = facade.models.add_provider(
        display_name="Gateway",
        provider_type="custom",
        protocol=protocol,
        base_url="https://gateway.test/v1",
    )
    provider_id = created.changed_provider_id
    assert provider_id is not None
    async with run_ready_app(app, size=(100, 34)) as pilot:
        screen = EndpointConfigurationScreen(facade.models.provider(provider_id))
        app.push_screen(screen)
        await pilot.pause()
        await screen._save_field("endpoint-model-id", "custom-model")
        choices = {choice.value: choice for choice in screen._choices}
        assert choices["endpoint-reasoning-effort"].label == "Thinking effort"
        assert choices["endpoint-reasoning-summary"].label == "Thinking summary"
        assert choices["endpoint-reasoning-config"].label == "Thinking settings (JSON)"
        assert not choices["endpoint-reasoning-summary"].disabled
        await select_choice(app, pilot, "endpoint-reasoning-summary", title="SUMMARY")
        options = app.screen.query_one("#choice-list", OptionList)
        assert not options.get_option(f"preset:{summary_preset}").disabled
        incompatible = (
            "anthropic-messages" if protocol == "openai-responses" else "openai-responses"
        )
        assert options.get_option(f"preset:{incompatible}").disabled
        await select_choice(app, pilot, f"preset:{summary_preset}")
        await wait_for_menu_action(pilot, screen)
        assert screen.draft().reasoning.capability.supported_summaries == summaries
        assert screen.draft().reasoning.capability.default.summary == summaries[0]
        await select_choice(app, pilot, "endpoint-reasoning-effort", title="EFFORT")
        options = app.screen.query_one("#choice-list", OptionList)
        assert not options.get_option(preset).disabled
        if protocol == "openai-responses":
            assert options.get_option("openai-chat-completions-effort").disabled
        await select_choice(app, pilot, preset)
        await wait_for_menu_action(pilot, screen)
        assert app.screen is screen
        assert screen._reasoning_effort_preset_name() == preset
        assert screen.draft().reasoning.capability.supported_summaries == summaries
        await select_choice(app, pilot, "endpoint-reasoning-summary", title="SUMMARY")
        assert all(choice.group == "PRESETS" for choice in app.screen._choices)
        assert all(choice.value.startswith("preset:") for choice in app.screen._choices)
        await select_choice(app, pilot, f"preset:{summary_preset}")
        await wait_for_menu_action(pilot, screen)
        assert screen.draft().reasoning.capability.default.summary == summaries[0]
        await screen._save_field("endpoint-display-name", "Main")
        expected = reasoning_effort_preset(preset)
        expected.capability.supported_summaries = summaries
        expected.capability.default.summary = summaries[0]
        expected.profile.summary = reasoning_summary_preset(summary_preset).profile.summary
        settings = next(c for c in screen._choices if c.value == "endpoint-reasoning-config")
        assert settings.trailing == settings.edit_value
        assert EndpointReasoningConfig.model_validate_json(settings.edit_value) == expected
        await select_choice(app, pilot, "endpoint-reasoning-config")
        assert json.loads(screen.editor.text) == expected.model_dump(mode="json", exclude_none=True)
        await pilot.press("escape")

        await select_choice(app, pilot, "endpoint-reasoning-summary", title="SUMMARY")
        await select_choice(app, pilot, "preset:none")
        await wait_for_menu_action(pilot, screen)
        cleared = screen.draft().reasoning
        assert cleared.capability.supported_summaries == ()
        assert cleared.capability.default.summary is None
        assert cleared.capability.default.effort == expected.capability.default.effort
        assert cleared.profile.effort == expected.profile.effort
        assert cleared.profile.summary == {}
        assert screen._reasoning_summary_label() == "None"

        expected.capability.default.effort = (
            "medium" if expected.capability.default.effort == "high" else "high"
        )
        expected.capability.default.summary = summaries[-1]
        screen.update_choices(
            await screen._save_field("endpoint-reasoning-config", expected.model_dump_json()),
            preferred_value="endpoint-reasoning-config",
        )
        assert screen._reasoning_effort_preset_name() is None
        assert screen._reasoning_summary_label() == ", ".join(value.title() for value in summaries)
        await select_choice(app, pilot, "endpoint-reasoning-summary", title="SUMMARY")
        await select_choice(app, pilot, f"preset:{summary_preset}")
        await wait_for_menu_action(pilot, screen)
        assert screen.draft().reasoning.capability.default.summary == summaries[-1]
        saved = await app.client.config.add_endpoint(provider_id, screen.draft())
        assert saved.reasoning == expected
        editor = EndpointConfigurationScreen(facade.models.provider(provider_id), saved)
        assert editor._reasoning_summary_label() == screen._reasoning_summary_label()
        assert editor.draft().reasoning is None


@pytest.mark.parametrize(
    ("protocol", "label", "api_path"),
    [
        ("openai-chat-completions", "OpenAI Chat Completions", "/chat/completions"),
        ("openai-responses", "OpenAI Responses", "/responses"),
        ("anthropic-messages", "Anthropic Messages", "/v1/messages"),
    ],
)
async def test_create_custom_provider_through_protocol_entry_and_preserve_on_edit(
    window_client, tmp_path, protocol, label, api_path
):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    facade = build_configuration(tmp_path)
    existing = {p.provider_id for p in facade.models.provider_catalog().providers}
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "+ provider", title="ADD PROVIDER")
        await select_choice(app, pilot, f"custom:{protocol}")
        await wait_for_screen(app, ProviderConfigurationScreen, title="ADD PROVIDER")
        screen = app.screen
        assert isinstance(screen, EditableChoiceScreen)
        assert all(choice.value != "provider-protocol" for choice in screen._choices)
        assert screen.values["provider-api-path"] == api_path
        for field, value in (
            ("provider-display-name", "Gateway"),
            ("provider-base-url", "https://gateway.test/v1"),
        ):
            await select_choice(app, pilot, field)
            await pilot.press("ctrl+u", *value, "enter")
            await pilot.pause()
        await select_choice(app, pilot, "provider-credential")
        await pilot.press("tab")
        await pilot.press(*"env:GATEWAY_KEY", "enter")
        await pilot.pause()
        await select_choice(app, pilot, "provider-save")
        await wait_until(
            lambda: len(facade.models.provider_catalog().providers) == len(existing) + 1,
            pilot,
            description="saved custom provider",
        )
        [provider] = [
            p for p in facade.models.provider_catalog().providers if p.provider_id not in existing
        ]
        provider_id = provider.provider_id
        assert provider.provider_type == "custom"
        assert provider.protocol == protocol
        assert provider.api_path == api_path
        assert provider.auth_driver == "static"
        assert provider.credential.reference == "env:GATEWAY_KEY"
        assert provider.endpoint_count == 0

        profile = profile_for_provider(provider, await app.client.config.provider_templates())
        assert profile.protocol == protocol
        editor = ProviderConfigurationScreen(profile, provider)
        protocol_choice = next(c for c in editor._choices if c.value == "provider-protocol")
        assert protocol_choice.disabled
        assert protocol_choice.trailing == label
        draft = replace(editor.draft(), timeout=15)
        updated = await app.client.config.update_provider(provider_id, draft)
        assert updated.protocol == protocol
        assert updated.api_path == api_path
        assert updated.timeout == 15
        before = facade.models.providers.config_path.read_bytes()
        with pytest.raises(ConfigError, match="protocol cannot be changed"):
            await app.client.config.update_provider(
                provider_id,
                replace(
                    draft,
                    protocol=(
                        "anthropic-messages"
                        if protocol != "anthropic-messages"
                        else "openai-chat-completions"
                    ),
                ),
            )
        assert facade.models.providers.config_path.read_bytes() == before


@pytest.mark.parametrize("api_path", ["/chat/completions", "/custom/path", ""])
async def test_custom_provider_path_edit_keeps_the_chosen_protocol(
    window_client, tmp_path, api_path
):
    profile = replace(
        CUSTOM_PROVIDER_PROFILES[0],
        base_url="https://gateway.test/v1",
        api_path=api_path,
    )
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        screen = ProviderConfigurationScreen(profile)
        app.push_screen(screen)
        await pilot.pause()
        assert all(choice.value != "provider-protocol" for choice in screen._choices)
        await select_choice(app, pilot, "provider-api-path")
        await pilot.press("ctrl+u", *"/gateway/chat", "enter")
        await pilot.pause()
        assert screen.draft().protocol == profile.protocol
        assert screen.draft().api_path == "/gateway/chat"


@pytest.mark.parametrize("provider_type", ["openai", "openai-codex", "anthropic"])
def test_template_protocol_is_visible_and_fixed(tmp_path, provider_type):
    template = build_configuration(tmp_path).models.provider_template(provider_type)
    screen = ProviderConfigurationScreen(ProviderSetupProfile.from_template(template))
    choice = next(c for c in screen._choices if c.value == "provider-protocol")
    assert choice.disabled
    assert screen.draft().protocol == template.protocol
    assert screen.draft().auth_driver == template.auth_driver
    assert screen.draft().api_key_env is None


def test_static_preset_credentials_remain_unbound_until_explicitly_configured(tmp_path):
    facade = build_configuration(tmp_path)
    template = facade.models.provider_template("deepseek")
    profile = ProviderSetupProfile.from_template(template)
    screen = ProviderConfigurationScreen(profile)
    credential = next(choice for choice in screen._choices if choice.value == "provider-credential")
    assert credential.trailing == ""
    assert screen.draft().api_key is None and screen.draft().api_key_env is None
    created = facade.models.add_provider(display_name="DeepSeek", provider_type="deepseek")
    provider = facade.models.provider(created.changed_provider_id)
    assert provider.credential.reference == "none"
    reopened = ProviderConfigurationScreen(profile, provider)
    assert reopened.draft().api_key_env is None


@pytest.mark.parametrize("profile", CUSTOM_PROVIDER_PROFILES)
def test_custom_connection_profile_selects_its_protocol_and_default_path(profile):
    screen = ProviderConfigurationScreen(replace(profile, base_url="https://gateway.test"))
    assert all(choice.value != "provider-protocol" for choice in screen._choices)
    assert screen.draft().protocol == profile.protocol
    assert screen.draft().api_path == profile.api_path

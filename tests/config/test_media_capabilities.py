import pytest

from ouro.bootstrap import build_configuration
from ouro.config.endpoints import ProviderEndpointConfig
from ouro.config.provider_models import ProviderConfig, ProviderRuntimeOptions
from ouro.config.provider_templates import provider_templates
from ouro.config.providers.runtime import merge_runtime_options, runtime_options_from_config
from ouro.kernel.errors import ConfigError
from ouro.providers.factory import build_runtime_adapter


@pytest.mark.parametrize(
    "protocol,encodable",
    [
        ("faux", set()),
        ("openai-chat-completions", {"image", "audio", "video"}),
        ("openai-responses", {"image"}),
        ("anthropic-messages", {"image"}),
    ],
)
@pytest.mark.parametrize("kind", ["image", "audio", "video"])
def test_protocol_encoding_limits_apply_to_every_declared_input_modality(protocol, encodable, kind):
    capability = {f"supports_{kind}_input": True}
    base_url = None if protocol == "faux" else "https://example.test"
    options = ProviderRuntimeOptions(
        protocol=protocol, model="media", base_url=base_url, **capability
    )
    config = dict(
        display_name="Media",
        provider_type="faux" if protocol == "faux" else "custom",
        protocol=protocol,
        base_url=base_url,
        endpoints=(ProviderEndpointConfig(model_id="media", **capability),),
    )
    if kind in encodable:
        ProviderConfig(**config)
        assert build_runtime_adapter(options).model.input_modalities == frozenset({kind})
    else:
        with pytest.raises(ValueError, match=f"does not support {kind} input"):
            ProviderConfig(**config)
        with pytest.raises(ConfigError, match=f"does not support {kind} input"):
            build_runtime_adapter(options)


def test_presets_only_enable_media_supported_by_the_configured_connection():
    video_templates = {"qwen", "kimi", "minimax", "doubao"}
    text_only_models = {
        "deepseek-v4-pro",
        "glm-5.3",
        "glm-5.2",
        "glm-5-turbo",
    }
    for template in provider_templates():
        for endpoint in template.endpoints:
            if not template.template_id.startswith("opencode-go"):
                assert endpoint.supports_image_input == (endpoint.model_id not in text_only_models)
            assert endpoint.supports_audio_input == (
                template.template_id == "gemini"
                or (
                    template.template_id == "doubao"
                    and endpoint.model_id == "doubao-seed-2-1-lite-260915"
                )
            )
            assert endpoint.supports_video_input == (template.template_id in video_templates)


@pytest.mark.parametrize("protocol", ["openai-responses", "anthropic-messages"])
@pytest.mark.parametrize("capability", ["supports_audio_input", "supports_video_input"])
def test_incompatible_media_capability_is_rejected_before_config_write(
    tmp_path, protocol, capability
):
    config = build_configuration(tmp_path)
    provider = config.models.add_provider(
        display_name="Test",
        provider_type="custom",
        protocol=protocol,
        base_url="https://example.test",
    )
    provider_id = provider.changed_provider_id
    before = config.models.provider(provider_id)
    with pytest.raises(ConfigError, match="does not support"):
        config.models.add_endpoint(provider_id, model="test", **{capability: True})
    assert config.models.provider(provider_id) == before
    with pytest.raises(ConfigError, match="does not support"):
        build_runtime_adapter(
            ProviderRuntimeOptions(
                protocol=protocol,
                model="test",
                base_url="https://example.test",
                **{capability: True},
            )
        )


def test_media_capabilities_round_trip_through_configuration_and_runtime_overrides(tmp_path):
    config = build_configuration(tmp_path)
    provider_id = config.models.add_provider(
        display_name="Test",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test",
    ).changed_provider_id
    created = config.models.add_endpoint(
        provider_id, model="av", supports_audio_input=True, supports_video_input=True
    )
    saved = build_configuration(tmp_path).models.provider(provider_id).endpoints[0]
    assert (
        saved.supports_audio_input and saved.supports_video_input and not saved.supports_image_input
    )
    config.models.update_endpoint(
        provider_id, created.changed_endpoint_id, display_name=None, supports_audio_input=False
    )
    updated = build_configuration(tmp_path).models.provider(provider_id).endpoints[0]
    assert not updated.supports_audio_input and updated.supports_video_input
    options = merge_runtime_options(
        ProviderRuntimeOptions(
            protocol="openai-chat-completions",
            model="av",
            base_url="https://example.test",
            supports_audio_input=True,
            supports_video_input=True,
        ),
        ProviderRuntimeOptions(supports_video_input=False),
    )
    assert options.supports_audio_input and options.supports_video_input is False
    adapter = build_runtime_adapter(options)
    assert adapter.model.input_modalities == frozenset({"audio"})


@pytest.mark.parametrize(
    "protocol", ["openai-chat-completions", "openai-responses", "anthropic-messages"]
)
def test_inline_system_capability_reaches_the_adapter(protocol):
    base = ProviderConfig(
        provider_id="p",
        display_name="Test",
        provider_type="custom",
        protocol=protocol,
        base_url="https://example.test",
        endpoints=(
            ProviderEndpointConfig(
                endpoint_id="m", model_id="m", supports_inline_system_messages=True
            ),
        ),
    )
    declared = runtime_options_from_config(base, endpoint_id="m")
    assert build_runtime_adapter(declared).model.supports_inline_system_messages
    disabled = merge_runtime_options(
        declared, ProviderRuntimeOptions(supports_inline_system_messages=False)
    )
    assert not build_runtime_adapter(disabled).model.supports_inline_system_messages

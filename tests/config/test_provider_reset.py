import pytest

from ouro.config import ProviderConfigManager
from ouro.config.provider_templates import get_provider_template
from ouro.kernel.errors import ConfigError


def test_reset_restores_codex_settings_and_routes_with_stable_identities(tmp_path):
    manager = ProviderConfigManager(tmp_path)
    template = get_provider_template("openai-codex")
    # A previous catalog has one retired route and lacks a route in today's preset.
    retired = template.endpoints[-1].model_copy(update={"endpoint_id": "retired"})
    original = template.model_copy(update={"endpoints": (*template.endpoints[:-1], retired)})
    created = manager.create_from_template(
        original,
        display_name="My subscription",
        headers={},
        timeout_seconds=12,
        base_url="https://example.test",
        make_default=True,
    )
    known = {
        item.template_endpoint_id: item.configured_endpoint_id
        for item in created.template.endpoints
    }
    missing = next(key for key in known if key not in {template.default_endpoint, "retired"})
    manager.remove_endpoint(created.provider_id, known[missing])
    manager.update_endpoint(created.provider_id, created.default_endpoint, model_id="my-model")
    custom = manager.create_endpoint(
        created.provider_id, display_name="Private", model_id="private", make_default=True
    )

    restored = manager.reset_provider(created.provider_id)
    assert restored.headers == template.headers
    assert restored.headers["session-id"].key == "session.id"
    assert restored.display_name == template.display_name
    assert restored.base_url == template.base_url
    assert restored.timeout_seconds == 60
    assert restored.provider_id == manager.snapshot().default_provider_id == created.provider_id
    assert restored.credential_ref == created.credential_ref
    assert restored.default_endpoint == known[template.default_endpoint]
    assert restored.endpoint(custom.endpoint_id) is None
    assert restored.endpoint(known["retired"]) is None
    assert len(restored.endpoints) == len(template.endpoints)
    for binding in restored.template.endpoints:
        key = binding.template_endpoint_id
        instance_id = binding.configured_endpoint_id
        if key in known:
            assert instance_id == known[key]
        endpoint = restored.endpoint(instance_id)
        assert endpoint.model_copy(update={"endpoint_id": key}) == template.endpoint(key)
    assert manager.reset_provider(created.provider_id) == restored
    assert ProviderConfigManager(tmp_path).get_provider(created.provider_id) == restored


@pytest.mark.parametrize("options", [{}, {"api_key": "fixture"}, {"api_key_env": "CUSTOM_KEY"}])
def test_reset_keeps_static_credential_binding_and_restores_creation_defaults(tmp_path, options):
    manager = ProviderConfigManager(tmp_path)
    template = get_provider_template("openai")
    created = manager.create_from_template(template, enabled=False, **options)
    restored = manager.reset_provider(created.provider_id)
    assert restored.enabled
    assert restored.credential_ref == created.credential_ref


@pytest.mark.parametrize("source", ["unbound", "custom", "retired"])
def test_reset_requires_an_existing_builtin_binding(tmp_path, source):
    manager = ProviderConfigManager(tmp_path)
    template = get_provider_template("openai")
    if source == "unbound":
        provider = manager.create_provider(display_name="Gateway", provider_type="openai")
    elif source == "custom":
        provider = manager.create_from_template(template, template_origin="custom")
    else:
        provider = manager.create_from_template(template.model_copy(update={"template_id": "gone"}))
    before = manager.config_path.read_bytes()
    with pytest.raises(ConfigError, match="template"):
        manager.reset_provider(provider.provider_id)
    assert manager.config_path.read_bytes() == before

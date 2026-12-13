"""Static package configuration and publication of effective settings."""

import json

import pytest

from ouro.adapters.plugins.store import check_package
from ouro.bootstrap import build_engine, plugin_store
from ouro.kernel.errors import ConfigError, ConflictError

OWNER = "dev.ouro.settings"


def package_source(root, module, *, slots=None):
    root.mkdir()
    (root / "plugin.py").write_text(module, encoding="utf-8")
    schema = {"type": "object", "x-ouro-credentials": slots or {}}
    (root / "configuration.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    return root


def test_credential_schema_is_validated_without_importing_code(tmp_path):
    package = package_source(tmp_path / "plugin", "raise AssertionError('unexpected import')")
    assert check_package(package)["valid"]
    schema = package / "configuration.schema.json"
    schema.write_text('{"type":"object","properties":{"a":{"$ref":"https://example.test/"}}}')
    with pytest.raises(ValueError, match="reference"):
        check_package(package)
    schema.write_text('{"type":"object","x-ouro-credentials":{"api":{"required":"yes"}}}')
    with pytest.raises(ValueError, match="credential"):
        check_package(package)


def test_static_configuration_preview_validates_slots_without_echoing_input(tmp_path):
    store = plugin_store(tmp_path / "home")
    package = package_source(tmp_path / "plugin", "pass", slots={"api": {"required": True}})
    assert not store.install(package, OWNER).enabled
    assert store.preview(OWNER, {}, {})["issues"][0]["code"] == "required"
    assert store.preview(OWNER, {}, {"api": "env:PLUGIN_KEY"})["valid"]
    for binding in ("PRIVATE_KEY", "env:1INVALID", {"value": ["PRIVATE_KEY"]}):
        issue = store.preview(OWNER, {}, {"api": binding})["issues"][0]
        assert issue["code"] == "invalid" and "PRIVATE_KEY" not in str(issue)
    assert (
        store.preview(OWNER, {}, {"api": "env:KEY", "other": "env:KEY"})["issues"][0]["code"]
        == "unknown"
    )


async def test_configured_package_loads_only_while_enabled(tmp_path):
    module = """from ouro.sdk.plugins import PluginRegistration
def register(ctx):
    with (ctx.data_dir / "calls").open("a") as calls:
        calls.write(str(ctx.config.get("value")))
    return PluginRegistration()
"""
    package = package_source(tmp_path / "plugin", module, slots={"api": {"required": True}})
    home = tmp_path / "home"
    async with build_engine(home) as engine:
        host = engine.plugins.host
        host.install(package, OWNER)
        with pytest.raises(ConflictError):
            host.install(package, OWNER)
        with pytest.raises(ConfigError, match="credential binding"):
            await host.configure(OWNER, config={})
        calls = home / "extensions" / "data" / OWNER / "calls"
        credentials = {"api": {"type": "inline", "value": "test-key"}}
        await host.configure(OWNER, config={"value": 1}, credentials=credentials)
        assert not calls.exists()
        assert await host.configure(OWNER, enabled=True)
        assert calls.read_text() == "1"
        revision = host.configuration(OWNER)["revision"]
        assert not await host.configure(OWNER, enabled=True, config={"value": 1})
        assert host.configuration(OWNER)["revision"] == revision
        assert await host.configure(OWNER, config={"value": 2}, expected_revision=revision)
        assert calls.read_text() == "12"
        assert host.configuration(OWNER)["revision"] != revision

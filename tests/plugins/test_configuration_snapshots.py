import json
from contextlib import closing

import pytest

from ouro.bootstrap import build_engine
from ouro.config.plugin_settings import PluginConfigurationCandidate
from ouro.kernel.errors import ConfigError


def test_candidate_owns_its_values():
    values = {"groups": [{"enabled": True}]}
    candidate = PluginConfigurationCandidate(
        plugin_id="sample", revision="editor", values=values, credential_refs={}
    )
    values["groups"][0]["enabled"] = False
    assert candidate.values == {"groups": [{"enabled": True}]}


@pytest.mark.parametrize("value", [float("nan"), float("inf"), (1, 2), {1: "x"}])
def test_editors_require_finite_json(value):
    with pytest.raises(ValueError):
        PluginConfigurationCandidate(
            plugin_id="sample", revision="editor", values={"nested": value}, credential_refs={}
        )


def package(tmp_path, registration, schema=None):
    path = tmp_path / "package"
    path.mkdir()
    (path / "plugin.py").write_text(registration, encoding="utf8")
    if schema is not None:
        (path / "configuration.schema.json").write_text(json.dumps(schema), encoding="utf8")
    return path


async def test_install_applies_nested_defaults_and_activation_checks_missing_values(tmp_path):
    path = package(
        tmp_path,
        "from ouro.sdk.plugins import PluginRegistration\n"
        "def register(ctx): return PluginRegistration()",
        {
            "type": "object",
            "required": ["label"],
            "properties": {
                "group": {"type": "object", "default": {}, "properties": {"n": {"default": 4}}}
            },
        },
    )
    async with build_engine(tmp_path / "home") as engine:
        host = engine.plugins.host
        await host.install(path, "sample")
        before = host.configuration("sample")
        assert (
            not before["enabled"] and before["values"] == {"group": {"n": 4}} and before["issues"]
        )
        with pytest.raises(ConfigError):
            await host.configure("sample", enabled=True)
        assert host.configuration("sample") == before
        await host.configure("sample", enabled=True, config={"label": "configured"})
        assert host.configuration("sample")["values"] == {"label": "configured", "group": {"n": 4}}


async def test_running_package_receives_detached_read_only_configuration(tmp_path):
    path = package(
        tmp_path,
        """from ouro.sdk.plugins import PluginRegistration
def register(ctx):
    values = ctx.config_values()
    values["groups"].clear()
    groups = ctx.config["groups"]
    assert isinstance(groups, tuple)
    try:
        groups[0]["enabled"] = False
    except TypeError:
        return PluginRegistration()
    raise AssertionError("Writable package settings")
""",
    )
    async with build_engine(tmp_path / "home") as engine:
        host = engine.plugins.host
        await host.install(path, "sample")
        offered = {"groups": [{"enabled": True}]}
        await host.configure("sample", enabled=True, config=offered)
        offered["groups"][0]["enabled"] = False
        host.configuration("sample")["values"]["groups"].clear()
        with closing(engine.snapshot()):
            assert host.configuration("sample")["values"] == {"groups": [{"enabled": True}]}

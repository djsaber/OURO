"""Private credential export, resolution and package activation."""

import pytest

from ouro.bootstrap import build_engine
from ouro.config.plugin_settings import PluginConfigurationCandidate, PluginConfigurationView
from ouro.kernel.errors import ConfigError
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.serialization import (
    InlinePluginCredential,
    credential_bindings_payload,
    parse_credential_bindings,
    resolve_credential_binding,
)
from tests.plugins.test_configuration import OWNER, package_source


def test_inline_credentials_round_trip_through_explicit_export():
    secret = "env:LITERAL_KEY"
    bindings = parse_credential_bindings({"api": {"type": "inline", "value": secret}})
    binding = bindings["api"]
    assert isinstance(binding, InlinePluginCredential)
    assert secret not in repr(binding) and secret not in binding.model_dump_json()
    assert resolve_credential_binding(binding, None) == secret
    assert parse_credential_bindings(credential_bindings_payload(bindings)) == bindings


@pytest.mark.parametrize("binding", [{"type": "other", "value": "PRIVATE"}, {"value": ["PRIVATE"]}])
def test_invalid_credential_shapes_do_not_echo_values(binding):
    with pytest.raises(ValueError, match="Credential bindings") as error:
        parse_credential_bindings({"api": binding})
    assert "PRIVATE" not in str(error.value)


async def test_required_credentials_are_resolved_on_each_activation(tmp_path, monkeypatch):
    literal = "env:LITERAL_KEY"
    module = """from ouro.sdk.plugins import Capabilities, Command, PluginRegistration, Result
def register(ctx):
    expected = (ctx.package_dir / "expected.txt").read_text()
    async def verify(session, arg):
        matched = ctx.credential("api") == expected and ctx.credential("other") is None
        return Result("matched" if matched else "incorrect")
    return PluginRegistration(Capabilities(commands=(Command("verify", "Check binding", verify),)))
"""
    package = package_source(tmp_path / "plugin", module, slots={"api": {"required": True}})
    (package / "expected.txt").write_text(literal)
    home = tmp_path / "home"
    binding = {"api": {"type": "inline", "value": literal}}
    monkeypatch.delenv("OURO_TEST_REQUIRED_KEY", raising=False)
    async with build_engine(home) as engine:
        host = engine.plugins.host
        await host.install(package, OWNER)
        with pytest.raises(ConfigError, match="cannot be resolved"):
            await host.configure(
                OWNER, enabled=True, credentials={"api": "env:OURO_TEST_REQUIRED_KEY"}
            )
        assert not host.configuration(OWNER)["enabled"]
        await host.configure(OWNER, enabled=True, credentials=binding)
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        assert (await engine.plugins.command(sid, "verify"))["content"] == "matched"
        view = PluginConfigurationView.model_validate(host.configuration(OWNER))
        assert literal not in repr(view) and literal not in view.model_dump_json()
        exported = view.candidate().model_dump_json(context={"include_secrets": True})
        assert (
            PluginConfigurationCandidate.model_validate_json(exported).credential_refs
            == view.credential_refs
        )
    async with build_engine(home) as engine:
        await engine.plugins.host.restart(OWNER)
        assert (await engine.plugins.command(sid, "verify"))["content"] == "matched"
        monkeypatch.setenv("OURO_TEST_REQUIRED_KEY", literal)
        assert await engine.plugins.configure(
            OWNER, credentials={"api": "env:OURO_TEST_REQUIRED_KEY"}
        )
        assert (await engine.plugins.command(sid, "verify"))["content"] == "matched"

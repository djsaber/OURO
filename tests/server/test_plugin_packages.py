"""Single-version package publication through independent engine clients."""

import asyncio
import json
from contextlib import closing

import pytest

from ouro.kernel.errors import ConfigError, ConflictError, MissingRecordError
from tests.server.test_engine_server import PausedProvider, windows

OWNER = "dev.example"
URL = "/v1/plugins/" + OWNER
MODULE = """from ouro.sdk.plugins import Capabilities, Command, PluginRegistration, Result

def register(ctx):
    async def describe(session, argument):
        version = (ctx.package_dir / "release.txt").read_text()
        return Result(version + ":" + ctx.config["label"])
    command = Command("package-info", "Show release", describe)
    return PluginRegistration(Capabilities(commands=(command,)))
"""


def source(path, version):
    path.mkdir()
    (path / "plugin.py").write_text(MODULE, encoding="utf-8")
    (path / "release.txt").write_text(version)
    (path / "pyproject.toml").write_text(f'[project]\nname = "{OWNER}"\nversion = "{version}"\n')
    schema = {"type": "object", "properties": {"label": {"type": "string", "default": "default"}}}
    (path / "configuration.schema.json").write_text(json.dumps(schema))
    return path


async def test_package_update_keeps_readers_and_replaces_one_installed_package(tmp_path):
    first = source(tmp_path / "first", "1")
    second = source(tmp_path / "second", "2")
    async with windows(tmp_path / "home", PausedProvider()) as (engine, _, a, b):
        package = await a.publish_plugin(str(first))
        assert package["name"] == OWNER and not package["enabled"]
        with pytest.raises(ConflictError):
            await b.publish_plugin(str(first))
        await a.request("PATCH", URL, enabled=True, config={"label": "sample"})
        original = await b.request("GET", URL + "/configuration")
        assert not (await a.request("PATCH", URL, config=original["values"]))["changed"]
        sid = (await a.request("POST", "/v1/sessions"))["meta"]["session_id"]
        command = f"/v1/sessions/{sid}/commands/package-info"
        assert (await b.request("POST", command))["content"] == "1:sample"
        with closing(engine.plugins.host.snapshot()) as reader:
            session = engine.sessions.query.get_session(sid)
            updated = await b.publish_plugin(str(second), owner=OWNER, update=True)
            assert updated["enabled"] and updated["version"] == "2"
            assert (await a.request("POST", command))["content"] == "2:sample"
            assert (await reader.commands["package-info"].invoke(session, ""))[
                "content"
            ] == "1:sample"
            assert len(list((tmp_path / "home/extensions/packages").iterdir())) == 2
        async with asyncio.timeout(3):
            while len(list((tmp_path / "home/extensions/packages").iterdir())) != 1:
                await asyncio.sleep(0.01)
        with pytest.raises(ConflictError):
            await a.request("PATCH", URL, config={"label": "stale"}, revision=original["revision"])
        rows = await b.request("GET", "/v1/plugins")
        assert [row["version"] for row in rows if row["name"] == OWNER] == ["2"]
        stable = await b.request("GET", URL + "/configuration")
        (first / "plugin.py").write_text('raise ValueError("Broken registration")')
        with pytest.raises(ValueError, match="Broken registration"):
            await a.publish_plugin(str(first), owner=OWNER, update=True)
        assert await b.request("GET", URL + "/configuration") == stable
        assert (await b.request("POST", command))["content"] == "2:sample"
        schema = {"type": "object", "properties": {"label": {"type": "integer"}}}
        (first / "configuration.schema.json").write_text(json.dumps(schema))
        with pytest.raises(ConfigError, match="label"):
            await a.publish_plugin(str(first), owner=OWNER, update=True)
        assert await b.request("GET", URL + "/configuration") == stable


async def test_disable_update_remove_and_reinstall_own_one_configuration(tmp_path):
    package = source(tmp_path / "package", "1")
    home = tmp_path / "home"
    async with windows(home, PausedProvider()) as (_, _, a, b):
        await a.publish_plugin(str(package))
        await b.request("PATCH", URL, enabled=True)
        private = home / "extensions" / "data" / OWNER / "private.txt"
        private.write_text("private")
        await a.request("PATCH", URL, enabled=False, config={"label": "chosen"})
        await b.publish_plugin(str(package), update=True)
        config = await a.request("GET", URL + "/configuration")
        assert not config["enabled"] and config["values"] == {"label": "chosen"}
        assert not any(
            c["name"] == "package-info" for c in await a.request("GET", "/v1/plugins/commands")
        )
        await b.request("DELETE", URL)
        assert private.read_text() == "private"
        with pytest.raises(MissingRecordError):
            await a.request("GET", URL + "/configuration")
        await b.publish_plugin(str(package))
        current = await a.request("GET", URL + "/configuration")
        assert (
            current["values"] == {"label": "default"} and current["revision"] != config["revision"]
        )
        with pytest.raises(ConflictError):
            await a.request("PATCH", URL, config={"label": "orphan"}, revision=config["revision"])
        with pytest.raises(ValueError, match="removed"):
            await b.request("DELETE", "/v1/plugins/goal")
        with pytest.raises(ValueError, match="reserved"):
            await b.publish_plugin(str(package), owner="goal", update=True)

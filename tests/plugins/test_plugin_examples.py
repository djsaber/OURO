from pathlib import Path

import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.errors import ConflictError
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from tests.server.test_engine_server import PausedProvider, windows

EXAMPLES = Path(__file__).parents[2] / "examples" / "plugins"


@pytest.mark.parametrize(
    ("directory", "owner"),
    [
        ("declarative-skill", "dev.ouro.examples.declarative_skill"),
        ("inprocess-command", "dev.ouro.examples.inprocess_command"),
        ("inprocess-observer", "dev.ouro.examples.observer"),
        ("inprocess-prompt-policy", "dev.ouro.examples.prompt_policy"),
    ],
)
async def test_documented_plugin_examples_activate(tmp_path, directory, owner):
    async with build_engine(tmp_path) as engine:
        host = engine.plugins.host
        published = await host.publish_source(
            str(EXAMPLES / directory), None, None, None, update=False, preview=False
        )
        assert published["name"] == owner and not published["enabled"]
        await engine.plugins.configure(owner, enabled=True)
        installed = next(p for p in engine.plugins.installed() if p["name"] == owner)
        assert installed["status"] == "active"
        if directory == "declarative-skill":
            assert installed["contributions"]["skills"] == ["daily-review"]
        elif directory == "inprocess-command":
            assert installed["contributions"]["commands"] == ["hello"]
        elif directory == "inprocess-prompt-policy":
            session = engine.sessions.create(SessionMeta(), SessionUiMeta())
            with pytest.raises(ConflictError, match="Remove the demonstration secret"):
                await engine.sessions.enqueue(
                    session.meta.session_id, QueuedInput({"text": "DEMO_SECRET=x"})
                )


async def test_configuration_playground_exercises_contract_without_business_logic(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OURO_CONFIGURATION_EXAMPLE_KEY", "synthetic-example-value")
    owner = "dev.ouro.configuration_playground"
    url = "/v1/plugins/" + owner
    async with windows(tmp_path, PausedProvider()) as (_, _, client, _):
        installed = await client.publish_plugin(str(EXAMPLES / "configuration-playground"))
        assert installed["contributions"] == {}
        view = await client.request("GET", url + "/configuration")
        assert any(issue["path"] == "/credentials/example_key" for issue in view["issues"])
        values = dict(view["values"])
        assert values["retry"] == {"count": 2, "delay": 0.5}
        for key, schema in view["schema"]["properties"].items():
            if "examples" in schema:
                values[key] = schema["examples"][0]
        credentials = {"example_key": "env:OURO_CONFIGURATION_EXAMPLE_KEY"}

        async def preview(values):
            return await client.request(
                "POST", url + "/preview", values=values, credential_refs=credentials
            )

        assert (await preview(values))["valid"]
        assert (await client.request("PATCH", url, config=values, credential_refs=credentials))[
            "changed"
        ]
        assert (await client.request("PATCH", url, enabled=True))["status"] == "active"
        view = await client.request("GET", url + "/configuration")
        for update, code in (
            ({"attempts": -1}, "minimum"),
            ({"labels": ["same", "same"]}, "uniqueItems"),
            ({"pair": ["x", 1, 2]}, "items"),
        ):
            invalid = await preview(view["values"] | update)
            assert not invalid["valid"] and any(i["code"] == code for i in invalid["issues"])
        values = view["values"] | {"mode": "advanced"}
        values.pop("advanced_options")
        assert any(
            i["path"] == "/values/advanced_options" for i in (await preview(values))["issues"]
        )


@pytest.mark.parametrize(
    ("package", "brand", "tools"),
    [
        ("tavily-search", "tavily", ("search", "extract", "crawl", "map")),
        ("deepseek-search", "deepseek", ("search", "fetch")),
    ],
)
async def test_search_package_requires_credentials_and_exposes_tools(
    tmp_path, package, brand, tools
):
    owner = f"dev.ouro.examples.{brand}_search"
    async with build_engine(tmp_path) as engine:
        host = engine.plugins.host
        await host.publish_source(
            str(EXAMPLES / package), None, None, None, update=False, preview=False
        )
        slot = f"{brand}_api_key"
        assert any(
            item["path"] == f"/credentials/{slot}" for item in host.configuration(owner)["issues"]
        )
        await engine.plugins.configure(
            owner, credentials={slot: {"type": "inline", "value": "test-key"}}
        )
        await engine.plugins.configure(owner, enabled=True)
        view = next(row for row in engine.plugins.installed() if row["name"] == owner)
        assert set(view["contributions"]["tools"]) == {f"{brand}__{name}" for name in tools}
        await engine.plugins.configure(owner, enabled=False)
        assert not next(row for row in host.installed() if row["name"] == owner)["enabled"]


async def test_workbench_command_builds_a_board_without_a_session(tmp_path):
    import json

    workspace = tmp_path / "work"
    workspace.mkdir()
    for name in ("first", "second"):
        (workspace / f"{name}.html").write_text(f"<h1>{name}</h1>", encoding="utf-8")
    (workspace / "designs.json").write_text(
        json.dumps(
            {
                "title": "Designs",
                "candidates": [
                    {"title": name, "path": f"{name}.html"} for name in ("first", "second")
                ],
            }
        ),
        encoding="utf-8",
    )
    async with windows(tmp_path / "home", PausedProvider()) as (_, _, client, _):
        published = await client.publish_plugin(str(EXAMPLES / "ui-workbench"))
        await client.request("PATCH", "/v1/plugins/" + published["name"], enabled=True)
        reply = await client.request(
            "POST",
            "/v1/plugins/commands/compare",
            argument="designs.json",
            workspace=str(workspace),
        )
        assert "error" not in reply["data"], reply
        (board,) = reply["data"]["files"]
        assert Path(board).is_file() and "second" in Path(board).read_text("utf-8")
        assert list(workspace.glob("comparison.html")) == []

import json

import pytest

from ouro.adapters.plugins.store import check_package
from ouro.bootstrap import plugin_store
from ouro.cli.main import main


def package(path, authors):
    path.mkdir(exist_ok=True)
    (path / "plugin.py").write_text(
        "raise RuntimeError('query loaded package code')", encoding="utf-8"
    )
    (path / "pyproject.toml").write_text(
        '[project]\nname = "example"\n' + authors, encoding="utf-8"
    )
    return path


@pytest.mark.parametrize(
    "authors, names",
    [
        ("", []),
        ('authors = [{name = "Example Team"}]', ["Example Team"]),
        ('authors = [{name = "Ada"}, {name = "Grace"}]', ["Ada", "Grace"]),
        ('authors = [{email = "maintainer@example.com"}]', []),
    ],
)
def test_author_survives_installation_and_queries(tmp_path, capsys, authors, names):
    home = tmp_path / "home"
    store = plugin_store(home)
    store.install(package(tmp_path / "source", authors), "example")
    for options in (["show", "example"], ["list"]):
        assert main(["plugin", *options, "--home", str(home), "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "ok"
        row = (
            next(r for r in result["plugins"] if r["name"] == "example")
            if "plugins" in result
            else result["plugin"]
        )
        assert row["authors"] == names


@pytest.mark.parametrize("authors", ['authors = ["name"]', 'authors = [{name = " "}]'])
def test_invalid_declared_author_is_reported_before_installation(tmp_path, authors):
    path = package(tmp_path / "source", authors)
    with pytest.raises(ValueError, match="authors"):
        check_package(path)


def test_builtin_queries_read_declared_author_without_loading_the_plugin(tmp_path):
    store = plugin_store(tmp_path / "home")
    store.builtins["example"] = package(tmp_path / "source", 'authors = [{name = "Team"}]')
    assert store.describe(store.get("example"))["authors"] == ["Team"]


async def test_author_follows_the_installed_update(tmp_path):
    source = package(tmp_path / "source", 'authors = [{name = "First"}]')
    from tests.server.test_engine_server import PausedProvider, windows

    async with windows(tmp_path / "home", PausedProvider()) as (_, _, client, _):
        await client.publish_plugin(str(source), owner="example", update=False)
        package(source, 'authors = [{name = "Second"}]')
        await client.publish_plugin(str(source), owner="example", update=True)
        row = await client.request("GET", "/v1/plugins/example")
        assert row["authors"] == ["Second"]
        assert [
            p["authors"]
            for p in await client.request("GET", "/v1/plugins")
            if p["name"] == "example"
        ] == [["Second"]]

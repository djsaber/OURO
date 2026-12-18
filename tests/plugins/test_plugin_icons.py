import base64
import json
from pathlib import Path

import pytest
from PIL import Image

from ouro.adapters.plugins.store import check_package
from ouro.bootstrap import plugin_store
from ouro.cli.main import main
from tests.server.test_engine_server import PausedProvider, windows


def package(root, icon="./assets/icon.png"):
    (root / "assets").mkdir(parents=True, exist_ok=True)
    (root / "plugin.py").write_text(
        "raise AssertionError('package query executed code')", encoding="utf-8"
    )
    declaration = "" if icon is None else "[tool.ouro]\nicon = " + json.dumps(icon)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "example"\n' + declaration, encoding="utf-8"
    )
    Image.new("RGB", (32, 32), "red").save(root / "assets/icon.png")
    return root


def data_url(path: Path):
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


async def test_queries_show_the_current_installed_icon_after_update(tmp_path):
    path = package(tmp_path / "source")
    async with windows(tmp_path / "home", PausedProvider()) as (_, _, client, _):
        await client.publish_plugin(str(path), owner="example")
        assert (await client.request("GET", "/v1/plugins/example"))["icon"] == data_url(
            path / "assets/icon.png"
        )
        Image.new("RGB", (32, 32), "blue").save(path / "assets/icon.png")
        await client.publish_plugin(str(path), owner="example", update=True)
        row = next(p for p in await client.request("GET", "/v1/plugins") if p["name"] == "example")
        assert row["icon"] == data_url(path / "assets/icon.png")
        assert (await client.request("GET", "/v1/plugins/example"))["icon"] == row["icon"]


def test_undeclared_icon_is_not_discovered(tmp_path):
    store = plugin_store(tmp_path / "home")
    installed = store.install(package(tmp_path / "source", None), "example")
    assert store.describe(installed)["icon"] is None


def test_cli_queries_serialize_the_packaged_icon(tmp_path, capsys):
    path = package(tmp_path / "source")
    home = tmp_path / "home"
    plugin_store(home).install(path, "example")
    assert main(["plugin", "show", "example", "--home", str(home), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["plugin"]["icon"] == data_url(path / "assets/icon.png")


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_unavailable_installed_icon_does_not_break_queries(tmp_path, damage):
    store = plugin_store(tmp_path / "home")
    installed = store.install(package(tmp_path / "source"), "example")
    icon = installed.path / "assets/icon.png"
    if damage == "missing":
        icon.unlink()
    else:
        icon.write_bytes(b"broken")
    assert store.describe(installed)["icon"] is None


@pytest.mark.parametrize(
    "icon",
    [
        "../outside.png",
        "assets/icon.png",
        "/icon.png",
        "https://example.com/icon.png",
        "./missing.png",
    ],
)
def test_invalid_declared_icon_paths_are_rejected(tmp_path, icon):
    with pytest.raises(ValueError, match="package icon"):
        check_package(package(tmp_path / "source", icon))


@pytest.mark.parametrize("kind", ["wrong_format", "oversized"])
def test_unavailable_icon_content_does_not_block_installation(tmp_path, kind):
    path = package(tmp_path / "source")
    (path / "assets/icon.png").write_bytes(
        b"raw" if kind == "wrong_format" else b"\x89PNG\r\n\x1a\n" + bytes(512 * 1024)
    )
    store = plugin_store(tmp_path / "home")
    assert store.describe(store.install(path, "example"))["icon"] is None


@pytest.mark.parametrize("kind", ["animated", "dimensions", "decode_failure"])
def test_icon_presentation_is_left_to_the_client(tmp_path, monkeypatch, kind):
    path = package(tmp_path / "source")
    icon = path / "assets/icon.png"
    if kind == "animated":
        Image.new("RGBA", (32, 32), "red").save(
            icon, save_all=True, append_images=[Image.new("RGBA", (32, 32), "blue")]
        )
    elif kind == "dimensions":
        Image.new("RGBA", (1025, 1)).save(icon)
    else:
        icon.write_bytes(b"\x89PNG\r\n\x1a\n")

    def unexpected_decode(*args, **kwargs):
        pytest.fail("package queries must not decode images")

    monkeypatch.setattr(Image, "open", unexpected_decode)
    store = plugin_store(tmp_path / "home")
    assert store.describe(store.install(path, "example"))["icon"] == data_url(icon)


def test_builtin_queries_include_icon_without_loading_package_code(tmp_path):
    path = package(tmp_path / "source")
    store = plugin_store(tmp_path / "home")
    store.builtins["example"] = path
    assert store.describe(store.get("example"))["icon"] == data_url(path / "assets/icon.png")

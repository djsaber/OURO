from __future__ import annotations

import json
from dataclasses import replace

from ouro.bootstrap import plugin_store
from ouro.cli.main import main


def install(home, source):
    source.mkdir()
    (source / "plugin.py").write_text("raise RuntimeError('must not execute')", encoding="utf-8")
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 0, "default": 2},
            "fail": {"type": "boolean", "default": False},
        },
        "x-ouro-credentials": {"optional": {}},
    }
    (source / "configuration.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    store = plugin_store(home)
    store.install(source, "dev.ouro.echo")
    return store


def test_cli_configuration_export_preview_and_apply(tmp_path, capsys):
    source = tmp_path / "package"
    home = tmp_path / "home"
    store = install(home, source)
    exported = tmp_path / "draft.json"
    suffix = ["--home", str(home), "--json"]
    assert (
        main(["plugin", "configuration", "dev.ouro.echo", "--export", str(exported), *suffix]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    view = payload["configuration"]
    assert view["schema_document"]["properties"]["count"]["type"] == "integer"
    candidate = json.loads(exported.read_text(encoding="utf-8"))
    assert candidate["plugin_id"] == view["name"]
    candidate["values"] = {"count": 6}
    exported.write_text(json.dumps(candidate), encoding="utf-8")
    before = store.index.read_bytes()
    command = ["plugin", "configure", "dev.ouro.echo", "--file", str(exported), *suffix]
    assert main([*command, "--preview"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["candidate"]["values"] == {"count": 6, "fail": False}
    assert store.index.read_bytes() == before
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "saved"
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "unchanged"
    assert main(["plugin", "configure", "dev.ouro.other", "--file", str(exported), *suffix]) != 0
    assert "target" in json.loads(capsys.readouterr().out)["error"]


def test_cli_static_preview_of_enabled_plugin_does_not_start_runtime(tmp_path, capsys):
    source = tmp_path / "package"
    home = tmp_path / "home"
    store = install(home, source)
    store.save(replace(store.get("dev.ouro.echo"), enabled=True))
    before = store.index.read_bytes()
    assert (
        main(
            [
                "plugin",
                "configure",
                "dev.ouro.echo",
                "--values",
                '{"count": 5}',
                "--preview",
                "--json",
                "--home",
                str(home),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["valid"] and result["scope"] == "current_host"
    assert not (home / "engine.json").exists()
    assert store.index.read_bytes() == before


def test_cli_inline_keys_are_redacted_in_output_and_preserved_in_explicit_export(tmp_path, capsys):
    home = tmp_path / "home"
    install(home, tmp_path / "package")
    suffix = ["--home", str(home), "--json"]
    secret = "opaque-cli-test-key"
    command = [
        "plugin",
        "configure",
        "dev.ouro.echo",
        "--values",
        "{}",
        "--credentials",
        json.dumps({"optional": {"type": "inline", "value": secret}}),
        *suffix,
    ]
    assert main([*command, "--preview"]) == 0
    assert secret not in capsys.readouterr().out
    assert main(command) == 0
    assert secret not in capsys.readouterr().out
    for action in ("show", "configuration"):
        assert main(["plugin", action, "dev.ouro.echo", *suffix]) == 0
        assert secret not in capsys.readouterr().out
    exported = tmp_path / "draft.json"
    assert (
        main(["plugin", "configuration", "dev.ouro.echo", "--export", str(exported), *suffix]) == 0
    )
    assert secret not in capsys.readouterr().out
    payload = json.loads(exported.read_text(encoding="utf-8"))
    assert payload["credential_refs"]["optional"]["value"] == secret
    assert main(["plugin", "configure", "dev.ouro.echo", "--file", str(exported), *suffix]) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "unchanged"

    managed_target = home / "config" / "agents.json"
    managed_target.parent.mkdir(parents=True, exist_ok=True)
    managed_target.write_text('{"agents": {}}\n', encoding="utf-8")
    assert (
        main(
            [
                "plugin",
                "configuration",
                "dev.ouro.echo",
                "--export",
                str(managed_target),
                *suffix,
            ]
        )
        != 0
    )
    assert "managed data paths" in capsys.readouterr().out
    assert managed_target.read_text(encoding="utf-8") == '{"agents": {}}\n'

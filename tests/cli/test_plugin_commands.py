from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ouro.bootstrap import build_engine
from ouro.cli.main import main
from ouro.config import ProviderConfigManager
from ouro.kernel.usage import UsageSelection
from ouro.providers import FauxProvider
from ouro.serialization.provider import ModelMetadata, RuntimeAdapter
from ouro.server.discovery import Endpoint, publish
from ouro.server.http import EngineServer


@pytest.mark.parametrize("exit_code", [0, 9])
def test_maintenance_cli_uses_private_directory_and_reports_command_status(
    tmp_path, capsys, exit_code
):
    plugin_id = "dev.ouro.removed"
    private = tmp_path / "extensions/data" / plugin_id
    private.mkdir(parents=True)
    result = main(
        [
            "plugin",
            "maintain",
            plugin_id,
            "--home",
            str(tmp_path),
            "--json",
            "--execute",
            sys.executable,
            "-c",
            f"from pathlib import Path; print(Path.cwd()); exit({exit_code})",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == ("ok" if exit_code == 0 else "failed")
    assert payload["stdout"].strip() == str(private)
    assert payload["returncode"] == exit_code
    assert result == (0 if exit_code == 0 else 1)


def test_purge_cli_removes_orphan_private_data_and_preserves_other_facts(tmp_path, capsys):
    plugin = "dev.ouro.removed"
    private = tmp_path / "extensions/data" / plugin
    private.mkdir(parents=True)
    (private / "owned.txt").write_text("private", encoding="utf-8")
    preserved = [
        tmp_path / "artifacts/report.txt",
        tmp_path / "extensions/data/dev.ouro.other/owned.txt",
    ]
    for path in preserved:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("retained", encoding="utf-8")
    args = ["plugin", "purge-data", plugin, "--home", str(tmp_path), "--json"]
    assert main(args) == 0
    purged = json.loads(capsys.readouterr().out)
    assert purged["status"] == "ok" and purged["plugin_status"] == "disabled"
    assert not private.exists()
    assert all(path.read_text(encoding="utf-8") == "retained" for path in preserved)
    assert main(args) == 0
    capsys.readouterr()
    assert main(["plugin", "purge-data", "../artifacts", "--home", str(tmp_path), "--json"]) != 0
    assert "plugin_id" in json.loads(capsys.readouterr().out)["error"]
    assert preserved[0].exists()


def test_package_validation_does_not_open_unrelated_usage_database(tmp_path, capsys):
    database = tmp_path / "ouro.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA user_version=88")
    original = database.read_bytes()
    source = Path(__file__).parents[2] / "examples/plugins/inprocess-command"
    assert main(["plugin", "validate", str(source), "--home", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert database.read_bytes() == original
    assert not (tmp_path / "engine.json").exists()


async def test_model_command_cli_uses_configured_route_and_closes_provider(
    tmp_path, capsys, monkeypatch
):
    configs = ProviderConfigManager(tmp_path)
    provider_id = configs.create_provider(
        display_name="Test",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://model.test",
    ).provider_id
    endpoint_id = configs.create_endpoint(
        provider_id, model_id="review", make_default=True
    ).endpoint_id
    configs.set_default_provider(provider_id)
    opened, closed = [], []

    class Provider(FauxProvider):
        async def close(self):
            closed.append(self)

    def build(options):
        provider = Provider()
        opened.append(provider)
        return RuntimeAdapter(
            provider,
            ModelMetadata(
                provider_id=options.provider_id,
                endpoint_id=options.endpoint_id,
                model_id=options.model,
            ),
        )

    monkeypatch.setattr(
        "ouro.bootstrap.authenticated_adapter_builder",
        lambda *args, provider_binder=None: build,
    )
    source = Path(__file__).parents[2] / "examples/plugins/model-review"
    args = ["--home", str(tmp_path), "--json"]
    plugin = "dev.ouro.examples.model_review"
    async with build_engine(tmp_path) as engine, EngineServer(engine) as server:
        publish(
            tmp_path / "engine.json",
            Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""),
        )
        for command in (["install", str(source)], ["enable", plugin]):
            assert await asyncio.to_thread(main, ["plugin", *command, *args]) == 0
            capsys.readouterr()
        assert not opened
        assert (
            await asyncio.to_thread(
                main,
                ["plugin", "run-command", f"{plugin}:model-review", "default Review this", *args],
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["output"] == "Hello from OURO."
        selection = UsageSelection(matches={"plugin": (plugin,)})
        [row] = engine.agents.usage.list_entries(selection, 10, None).rows
        assert row.entry.endpoint_id == endpoint_id and row.entry.run_id is None
        assert row.entry.session_id is None and row.entry.input_tokens == 1
    assert len(opened) == 1 and opened == closed


def test_plugin_cli_full_lifecycle_without_model_provider(tmp_path, capsys) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "pyproject.toml").write_text('[project]\nname = "dev.ouro.cli"\n')
    (source / "configuration.schema.json").write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {"mode": {"type": "string"}},
                "additionalProperties": False,
            }
        ),
        encoding="utf-8",
    )
    example = Path(__file__).parents[2] / "examples/plugins/inprocess-command/plugin.py"
    (source / "plugin.py").write_bytes(example.read_bytes())
    home = tmp_path / "home"

    assert main(["plugin", "validate", str(source), "--home", str(home), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert main(["plugin", "install", str(source), "--home", str(home), "--json"]) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["status"] == "ok"
    assert installed["plugin"]["status"] == "disabled"

    assert main(["plugin", "list", "--home", str(home), "--json"]) == 0
    listed_payload = json.loads(capsys.readouterr().out)
    assert listed_payload["status"] == "ok"
    listed = next(p for p in listed_payload["plugins"] if not p["builtin"])
    assert listed["plugin_id"] == "dev.ouro.cli"
    assert not listed["builtin"]
    assert "scope" not in listed
    assert main(["plugin", "show", "dev.ouro.cli", "--home", str(home), "--json"]) == 0
    detail_payload = json.loads(capsys.readouterr().out)
    assert detail_payload["status"] == "ok"
    detail = detail_payload["plugin"]
    assert not detail["enabled"]
    assert "trust" not in detail
    assert main(["plugin", "enable", "dev.ouro.cli", "--home", str(home), "--json"]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert enabled["status"] == "ok" and enabled["plugin"]["status"] == "active"

    assert main(["plugin", "commands", "--home", str(home), "--json"]) == 0
    commands_payload = json.loads(capsys.readouterr().out)
    assert commands_payload["status"] == "ok"
    assert "dev.ouro.cli:hello" in {c["command_id"] for c in commands_payload["commands"]}
    from ouro.server.client import EngineClient

    async def new_session():
        async with await EngineClient.connect(home) as client:
            return (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]

    assert (
        main(
            [
                "plugin",
                "run-command",
                "dev.ouro.cli:hello",
                "world",
                "--session",
                asyncio.run(new_session()),
                "--home",
                str(home),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["output"] == "Hello, world!"

    assert (
        main(
            [
                "plugin",
                "configure",
                "dev.ouro.cli",
                "--values",
                '{"mode":"test"}',
                "--home",
                str(home),
                "--json",
            ]
        )
        == 0
    )
    configured = json.loads(capsys.readouterr().out)
    assert configured["status"] == "ok" and configured["plugin_status"] == "active"
    assert main(["plugin", "check", "dev.ouro.cli", "--home", str(home), "--json"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["status"] == "ok" and checked["plugin"]["status"] == "active"

    assert main(["plugin", "disable", "dev.ouro.cli", "--home", str(home), "--json"]) == 0
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["status"] == "ok" and disabled["plugin"]["status"] == "disabled"
    assert main(["plugin", "remove", "dev.ouro.cli", "--home", str(home), "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["status"] == "ok" and removed["removed"] is True
    assert main(["plugin", "gc", "--home", str(home), "--json"]) == 0
    gc_payload = json.loads(capsys.readouterr().out)
    assert gc_payload["status"] == "ok" and "removed" in gc_payload


def test_plugin_cli_has_no_workspace_install_scope(tmp_path) -> None:
    with pytest.raises(SystemExit):
        main(
            [
                "plugin",
                "install",
                str(tmp_path),
                "--scope",
                "workspace",
                "--home",
                str(tmp_path / "home"),
            ]
        )


def test_inspecting_unreadable_package_settings_preserves_the_index(tmp_path, capsys):
    home = tmp_path / "home"
    root = home / "extensions"
    root.mkdir(parents=True)
    index = root / "settings.json"
    index.write_text("corrupt package index")
    assert main(["plugin", "list", "--home", str(home), "--json"]) == 7
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "failed" and report["error_type"] == "PluginStateFormatError"
    assert index.read_text() == "corrupt package index"
    assert not list(root.glob("settings.invalid-*.json"))
    assert not (home / "engine.json").exists()


def test_plugin_cli_reports_validation_and_compatibility(tmp_path, capsys) -> None:
    invalid = tmp_path / "invalid"
    invalid.mkdir()
    assert main(["plugin", "validate", str(invalid), "--home", str(tmp_path), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["valid"] is False
    assert result["diagnostics"][0]["code"] == "plugin_validation_failed"

    community = tmp_path / "community"
    (community / ".claude-plugin").mkdir(parents=True)
    (community / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    assert main(["plugin", "import-report", str(community), "--home", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source_format"] == "claude"


def test_plugin_cli_scaffold_and_explicit_reload_flow(tmp_path, capsys) -> None:
    source = tmp_path / "starter"
    home = tmp_path / "home"
    scaffold = [
        "plugin",
        "scaffold",
        str(source),
        "--plugin-id",
        "dev.ouro.starter",
        "--name",
        "Starter plugin",
        "--home",
        str(home),
        "--json",
    ]

    assert main(scaffold) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["plugin_id"] == "dev.ouro.starter"
    assert (source / "plugin.py").is_file() and (source / "pyproject.toml").is_file()
    assert main(["plugin", "validate", str(source), "--home", str(home), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert main(["plugin", "install", str(source), "--home", str(home), "--json"]) == 0
    assert not json.loads(capsys.readouterr().out)["plugin"]["enabled"]
    assert main(["plugin", "enable", "dev.ouro.starter", "--home", str(home), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["plugin"]["status"] == "active"
    assert main(["plugin", "show", "dev.ouro.starter", "--home", str(home), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["plugin"]["display_name"] == "Starter plugin"
    assert (
        main(
            [
                "plugin",
                "run-command",
                "dev.ouro.starter:hello",
                "world",
                "--home",
                str(home),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["output"] == "Hello, world!"

    project = source / "pyproject.toml"
    project.write_text(project.read_text("utf-8").replace("0.1.0", "2.0.0"), encoding="utf-8")
    assert (
        main(
            [
                "plugin",
                "reload",
                "dev.ouro.starter",
                str(source),
                "--home",
                str(home),
                "--json",
            ]
        )
        == 0
    )
    reloaded = json.loads(capsys.readouterr().out)
    assert reloaded["status"] == "ok"
    assert reloaded["plugin"]["status"] == "active"
    assert reloaded["plugin"]["version"] == "2.0.0"


def test_plugin_compatibility_report_categorizes_each_outcome(tmp_path, capsys) -> None:
    community = tmp_path / "pi-package"
    (community / "examples" / "SKILL.md").mkdir(parents=True)
    (community / "skills" / "review").mkdir(parents=True)
    (community / "skills" / "review" / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review work.\n---\n\nInstructions.\n",
        encoding="utf-8",
    )
    (community / "package.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "keywords": ["pi"],
                "mcpServers": {"notes": {"command": "notes-server"}},
                "hooks": {"observe": {"event": "after_run"}},
            }
        ),
        encoding="utf-8",
    )

    assert main(["plugin", "import-report", str(community), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["source_format"] == "pi"
    assert report["outcome_counts"] == {
        "supported": 1,
        "converted": 1,
        "ignored": 1,
        "incompatible": 1,
    }
    targets = [item.get("ouro_target") for item in report["items"]]
    skill = next(item for item in report["items"] if item["kind"] == "skill")
    assert skill["identity"] == "skills/review" and "Capabilities.skills" in skill["ouro_target"]
    assert any(target and "Capabilities.mcp" in target for target in targets)

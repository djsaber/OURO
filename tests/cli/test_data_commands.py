from __future__ import annotations

import json

import pytest

from ouro.cli.main import main
from ouro.config.prompts import PromptConfigManager, PromptDraft
from ouro.config.providers.manager import ProviderConfigManager
from ouro.transfer.service import DataTransferRequest, DataTransferService
from tests.transfer.transfer_data import create_session, session_titles


@pytest.mark.parametrize(
    "kind",
    ["providers", "provider-templates", "mcp", "agents", "prompts", "sessions", "skills"],
)
def test_unified_data_command_round_trip(tmp_path, capsys, kind):
    source, target = tmp_path / "source", tmp_path / "target"
    archive = tmp_path / "export with spaces.zip"
    for action, home in (("export", source), ("import", target)):
        assert (
            main(
                [
                    "data",
                    action,
                    "--kind",
                    kind,
                    "--home",
                    str(home),
                    "--path",
                    str(archive),
                    "--json",
                ]
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "ok"
        assert result["kind"] == kind
        assert result["action"] == action
    if kind not in {"skills", "sessions"}:
        assert not (target / "sessions").exists()
        assert not (target / "sessions.sqlite3").exists()


def test_data_cli_round_trips_personal_prompts_without_restart_notice(tmp_path, capsys):
    source, target = tmp_path / "source", tmp_path / "target"
    PromptConfigManager(source).save_entry(
        "replacement",
        PromptDraft(description="Portable", text="Use this system prompt", enabled=True),
        expected_revision=0,
    )
    archive = tmp_path / "prompts.zip"

    for action, home in (("export", source), ("import", target)):
        assert (
            main(
                [
                    "data",
                    action,
                    "--kind",
                    "prompts",
                    "--home",
                    str(home),
                    "--path",
                    str(archive),
                ]
            )
            == 0
        )
        output = capsys.readouterr().out
        assert f"{action.title()}ed prompts: 1 configuration" in output
        assert "Restart running OURO hosts" not in output

    imported = PromptConfigManager(target).snapshot().config
    assert imported.system_prompt == "Use this system prompt"
    assert imported.replacements[0].description == "Portable"


def test_data_import_cli_selects_several_sessions_from_full_archive(tmp_path, capsys):
    source = tmp_path / "source"
    for identity in ("ses_one", "ses_two", "ses_three"):
        create_session(source, identity)
    archive = tmp_path / "all.zip"
    assert (
        main(
            ["data", "export", "--kind", "sessions", "--home", str(source), "--path", str(archive)]
        )
        == 0
    )
    assert (
        main(
            [
                "data",
                "import",
                "--kind",
                "sessions",
                "--home",
                str(tmp_path / "target"),
                "--path",
                str(archive),
                "--id",
                "ses_one",
                "--id",
                "ses_three",
            ]
        )
        == 0
    )
    assert set(session_titles(tmp_path / "target")) == {"ses_one", "ses_three"}
    assert "Imported sessions: 2" in capsys.readouterr().out


def test_data_cli_failure_is_json_and_does_not_overwrite_configuration(tmp_path, capsys):
    providers = ProviderConfigManager(tmp_path)
    providers.create_provider(
        display_name="Example",
        provider_type="custom",
        protocol="openai-chat-completions",
    )
    before = providers.config_path.read_bytes()
    assert (
        main(
            [
                "data",
                "import",
                "--kind",
                "providers",
                "--home",
                str(tmp_path),
                "--path",
                str(tmp_path / "missing.zip"),
                "--replace",
                "--json",
            ]
        )
        != 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed"
    assert result["error_type"] == "DataTransferError"
    assert providers.config_path.read_bytes() == before


@pytest.mark.parametrize("flag", ["--skip-existing", "--replace"])
def test_session_import_cli_conflict_policy(tmp_path, capsys, flag):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_one", "Incoming")
    create_session(target, "ses_one", "Original")
    archive = tmp_path / "sessions.zip"
    DataTransferService(source).transfer(
        DataTransferRequest(action="export", kind="sessions", path=archive)
    )
    assert (
        main(
            [
                "data",
                "import",
                "--kind",
                "sessions",
                "--path",
                str(archive),
                "--home",
                str(target),
                flag,
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["skipped"] == (1 if flag == "--skip-existing" else 0)
    assert result["replaced"] == (1 if flag == "--replace" else 0)
    assert session_titles(target)["ses_one"] == ("Incoming" if flag == "--replace" else "Original")


@pytest.mark.parametrize("name", ["ouro.db", "ouro.db-wal", "ouro.db-shm", "engine.json"])
def test_export_protects_engine_files_with_replace(tmp_path, capsys, name):
    create_session(tmp_path, "ses_one", "Original")
    path = tmp_path / name
    before = path.read_bytes() if path.exists() else None
    assert (
        main(
            [
                "data",
                "export",
                "--kind",
                "sessions",
                "--home",
                str(tmp_path),
                "--path",
                str(path),
                "--replace",
                "--json",
            ]
        )
        != 0
    )
    assert "managed data paths" in capsys.readouterr().out
    assert (path.read_bytes() if path.exists() else None) == before
    assert session_titles(tmp_path) == {"ses_one": "Original"}

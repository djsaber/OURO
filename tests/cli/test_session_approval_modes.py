from __future__ import annotations

import json

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.main import main
from ouro.cli.parser import build_parser


def test_run_parser_accepts_session_approval_mode() -> None:
    args = build_parser().parse_args(["run", "--approval-mode", "review", "--unattended", "hello"])

    assert args.approval_mode == "review"
    assert args.unattended is True


def test_run_parser_accepts_afk_preset() -> None:
    args = build_parser().parse_args(["run", "--afk", "hello"])

    assert args.afk is True
    assert args.approval_mode is None
    assert args.unattended is None


def test_run_cli_persists_session_approval_mode(tmp_path, capsys) -> None:
    code = main(
        [
            "run",
            "--json",
            "--home",
            str(tmp_path),
            "--approval-mode",
            "review",
            "hello",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["approval_mode"] == "review"
    assert payload["unattended"] is False
    with SQLiteStore(tmp_path) as store:
        session = store.query.get_session(payload["session_id"]).meta
    assert session.approval_mode == "review"
    assert session.unattended is False


def test_run_cli_persists_afk_policy_pair(tmp_path, capsys) -> None:
    run = ["run", "--json", "--home", str(tmp_path)]
    code = main([*run, "--afk", "hello"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["approval_mode"] == "full_auto"
    assert payload["unattended"] is True
    with SQLiteStore(tmp_path) as store:
        session = store.query.get_session(payload["session_id"]).meta
    assert session.approval_mode == "full_auto"
    assert session.unattended is True

    assert main([*run, "--session", session.session_id, "--approval-mode", "review", "next"]) == 0
    reopened = json.loads(capsys.readouterr().out)
    assert reopened["approval_mode"] == "review"
    assert reopened["unattended"] is True


def test_session_approval_mode_and_unattended_commands_update_existing_session(
    tmp_path, capsys
) -> None:
    assert main(["run", "--json", "--home", str(tmp_path), "hello"]) == 0
    session_id = json.loads(capsys.readouterr().out)["session_id"]

    code = main(
        [
            "session",
            "approval-mode",
            session_id,
            "review",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["session"]["approval_mode"] == "review"
    assert payload["session"]["unattended"] is False

    code = main(["session", "unattended", session_id, "on", "--home", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["session"]["approval_mode"] == "review"
    assert payload["session"]["unattended"] is True


def test_session_afk_command_updates_existing_session_atomically(tmp_path, capsys) -> None:
    assert main(["run", "--json", "--home", str(tmp_path), "hello"]) == 0
    session_id = json.loads(capsys.readouterr().out)["session_id"]

    for state, approval, unattended in (
        ("on", "full_auto", True),
        ("off", "ask", False),
    ):
        assert main(["session", "afk", session_id, state, "--home", str(tmp_path), "--json"]) == 0
        session = json.loads(capsys.readouterr().out)["session"]
        assert (session["approval_mode"], session["unattended"]) == (approval, unattended)

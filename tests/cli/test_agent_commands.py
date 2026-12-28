from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ouro.bootstrap import build_configuration, build_engine
from ouro.cli.main import main


def _json_command(args: list[str], capsys) -> tuple[int, dict[str, Any]]:
    code = main(args)
    return code, json.loads(capsys.readouterr().out)


async def _host_tree(home: str, root_session_id: str) -> dict[str, Any]:
    async with build_engine(Path(home)) as engine:
        return engine.agents.tree_snapshot(root_session_id)


def test_agent_definition_cli_default_model_requires_system_route(tmp_path, capsys) -> None:
    command = [
        "agent",
        "definition",
        "create",
        "--name",
        "Reader",
        "--description",
        "Read evidence.",
        "--system-prompt",
        "Read carefully.",
        "--model",
        "default",
        "--home",
        str(tmp_path),
        "--json",
    ]
    code, failed = _json_command(command, capsys)
    assert code != 0
    assert "system default endpoint is not configured" in failed["error"]

    build_configuration(tmp_path).models.add_provider(
        display_name="Primary", provider_type="openai", make_default=True
    )
    code, created = _json_command(command, capsys)
    assert code == 0
    assert created["catalog"]["definitions"][1]["model"] == "default"


def test_agent_definition_cli_crud_and_tool_compatibility_without_provider(
    tmp_path,
    capsys,
) -> None:
    home = str(tmp_path)

    code, listed = _json_command(
        ["agent", "definition", "list", "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert listed["status"] == "ok"
    assert listed["catalog"]["definitions"][0]["agent_id"] == "general"

    code, tools = _json_command(
        ["agent", "definition", "tools", "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert "Read" in {item["name"] for item in tools["tools"]}

    code, created = _json_command(
        [
            "agent",
            "definition",
            "create",
            "--name",
            "Reader",
            "--description",
            "Read bounded evidence.",
            "--system-prompt",
            "Read only.",
            "--tool",
            "Read",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    assert created["catalog"]["effective_from"] == "next_decision"

    reader_id = created["catalog"]["definitions"][1]["agent_id"]

    code, shown = _json_command(
        ["agent", "definition", "show", reader_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert shown["definition"]["system_prompt"] == "Read only."
    assert shown["definition"]["editable"] is True

    code, updated = _json_command(
        [
            "agent",
            "definition",
            "update",
            reader_id,
            "--name",
            "Researcher",
            "--description",
            "Research bounded evidence.",
            "--system-prompt",
            "Research only.",
            "--all-tools",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0

    code, copied = _json_command(
        [
            "agent",
            "definition",
            "copy",
            "general",
            "--name",
            "General Copy",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0

    code, deleted = _json_command(
        [
            "agent",
            "definition",
            "delete",
            reader_id,
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0

    code, rejected = _json_command(
        [
            "agent",
            "definition",
            "delete",
            "general",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 2
    assert rejected["status"] == "failed"
    assert rejected["error_type"] == "ConfigError"


def test_agent_runtime_cli_uses_application_services_and_stable_dtos(tmp_path, capsys) -> None:
    home = str(tmp_path)
    code, parent = _json_command(
        ["run", "--json", "--home", home, "Create a parent Run."],
        capsys,
    )
    assert code == 0
    assert parent["status"] == "completed"

    code, spawned = _json_command(
        [
            "agent",
            "spawn",
            str(parent["session_id"]),
            str(parent["run_id"]),
            "general",
            "Complete one unattended child task.",
            "--description",
            "CLI child",
            "--request-id",
            "cli/spawn-1",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    child = spawned["agent"]
    assert child["status"] == "completed"
    assert child["revision"] >= 1
    delegation_id = str(child["delegation_id"])

    code, listed = _json_command(
        ["agent", "list", str(parent["session_id"]), "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert [item["delegation_id"] for item in listed["agents"]] == [delegation_id]

    code, shown = _json_command(
        ["agent", "show", delegation_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert shown["agent"]["final_text"] == "Hello from OURO."

    code, followed = _json_command(
        [
            "agent",
            "send",
            delegation_id,
            "Continue once.",
            "--request-id",
            "cli/follow-up-1",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    assert followed["agent"]["status"] == "completed"
    assert followed["agent"]["revision"] > child["revision"]

    code, waited = _json_command(
        ["agent", "wait", delegation_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert waited["wait"]["completed"] is True

    code, interactions = _json_command(
        [
            "agent",
            "interactions",
            str(parent["session_id"]),
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    assert interactions["interactions"] == []

    code, interrupted = _json_command(
        ["agent", "interrupt", delegation_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert interrupted["agent"]["status"] == "completed"

    code, closed = _json_command(
        ["agent", "close", delegation_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert closed["agent"]["control_state"] == "closed"

    code, tree = _json_command(
        ["agent", "tree", str(parent["session_id"]), "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert tree["tree"]["nodes"][0]["control_state"] == "closed"
    assert tree["tree"] == asyncio.run(_host_tree(home, str(parent["session_id"])))


def test_agent_runtime_config_cli_is_typed(tmp_path, capsys) -> None:
    home = str(tmp_path)
    code, initial = _json_command(
        ["config", "agents", "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert initial["agents"]["spawn_policy"]["allowed_agent_id_patterns"] == ["*"]

    code, updated = _json_command(
        [
            "config",
            "agents",
            "--allow-agent",
            "general",
            "--allow-agent",
            "review-*",
            "--allow-model",
            "openai/*",
            "--execution-mode",
            "sync",
            "--no-write",
            "--no-mcp",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    assert updated["agents"]["spawn_policy"]["allowed_agent_id_patterns"] == [
        "general",
        "review-*",
    ]
    policy = updated["agents"]["spawn_policy"]
    assert policy["allowed_model_patterns"] == ["openai/*"]
    assert policy["allowed_execution_modes"] == ["sync"]
    assert policy["allow_write"] is False
    assert policy["allow_mcp"] is False
    assert updated["change"]["effective_from"] == "next_request"


def test_agent_definition_cli_approval_and_unattended_flags_and_handle_display(
    tmp_path, capsys
) -> None:
    home = str(tmp_path)

    code, created = _json_command(
        [
            "agent",
            "definition",
            "create",
            "--name",
            "Pinned Worker",
            "--description",
            "Fixed policy worker.",
            "--system-prompt",
            "Work carefully.",
            "--approval-mode",
            "review",
            "--no-unattended",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    worker_id = created["catalog"]["definitions"][1]["agent_id"]

    code, shown = _json_command(
        ["agent", "definition", "show", worker_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert shown["definition"]["approval_mode"] == "review"
    assert shown["definition"]["unattended"] is False

    # Spawn via CLI and verify handle exposes the child's resolved approval_mode and unattended.
    code, parent = _json_command(
        ["run", "--json", "--approval-mode", "ask", "--unattended", "--home", home, "Parent."],
        capsys,
    )
    assert code == 0
    code, spawned = _json_command(
        [
            "agent",
            "spawn",
            str(parent["session_id"]),
            str(parent["run_id"]),
            worker_id,
            "Run pinned worker.",
            "--description",
            "Pinned CLI child",
            "--request-id",
            "cli/pinned-1",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    assert spawned["agent"]["approval_mode"] == "review"
    assert spawned["agent"]["unattended"] is False

    # Update back to inherit both approval_mode and unattended.
    code, updated = _json_command(
        [
            "agent",
            "definition",
            "update",
            worker_id,
            "--name",
            "Pinned Worker",
            "--description",
            "Inherited now.",
            "--system-prompt",
            "Work carefully.",
            "--approval-mode",
            "inherit",
            "--inherit-unattended",
            "--home",
            home,
            "--json",
        ],
        capsys,
    )
    assert code == 0
    code, shown_after = _json_command(
        ["agent", "definition", "show", worker_id, "--home", home, "--json"],
        capsys,
    )
    assert code == 0
    assert shown_after["definition"]["approval_mode"] is None
    assert shown_after["definition"]["unattended"] is None

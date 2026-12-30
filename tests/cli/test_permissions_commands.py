from __future__ import annotations

import json

import pytest

from ouro.cli.main import main
from ouro.config.permissions import PermissionConfigManager
from ouro.kernel.errors import ConfigError


def test_config_permissions_default_json(tmp_path, capsys) -> None:
    code = main(["config", "permissions", "--home", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["status"] == "ok"
    assert payload["tools"] == {}
    assert payload["plugins"] == {}
    assert payload["reviewer_id"] == "builtin.rules"


def test_config_permissions_set_tool(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "permissions",
            "--tool",
            "Write",
            "--policy",
            "ask",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["status"] == "ok"
    assert payload["tools"] == {"ouro.host/tools/Write": "ask"}

    manager = PermissionConfigManager(tmp_path)
    snapshot = manager.snapshot()
    assert snapshot.tools == {"ouro.host/tools/Write": "ask"}


def test_config_permissions_sets_and_clears_plugin_default(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "permissions",
            "--plugin",
            "dev.ouro.deploy",
            "--policy",
            "deny",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["plugins"] == {"dev.ouro.deploy": "deny"}

    code = main(
        [
            "config",
            "permissions",
            "--plugin",
            "dev.ouro.deploy",
            "--policy",
            "clear",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["plugins"] == {}


def test_config_permissions_rejects_policy_without_target(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "permissions",
            "--policy",
            "deny",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 2
    assert payload["error_type"] == "ConfigError"


def test_config_permissions_invalid_policy(tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(
            [
                "config",
                "permissions",
                "--tool",
                "Write",
                "--policy",
                "invalid",
                "--home",
                str(tmp_path),
            ]
        )

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "invalid choice" in captured.err.lower()


def test_config_permissions_human_readable(tmp_path, capsys) -> None:
    main(["config", "permissions", "--tool", "Write", "--policy", "ask", "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert "ouro.host/tools/Write" in captured.out
    assert "ask" in captured.out


def test_config_permissions_human_readable_includes_plugin_defaults(tmp_path, capsys) -> None:
    PermissionConfigManager(tmp_path).set_plugin_policy("dev.ouro.deploy", "deny")

    code = main(["config", "permissions", "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 0
    assert "Plugin tool policies:" in captured.out
    assert "dev.ouro.deploy: deny" in captured.out


def test_config_permissions_supports_hard_deny_and_reviewer_settings(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "permissions",
            "--tool",
            "ouro.host/tools/Bash",
            "--policy",
            "deny",
            "--reviewer",
            "custom.reviewer",
            "--reviewer-timeout",
            "5",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["tools"]["ouro.host/tools/Bash"] == "deny"
    assert payload["reviewer_id"] == "custom.reviewer"
    assert payload["reviewer_timeout_seconds"] == 5.0


@pytest.mark.parametrize(
    "permissions",
    [
        "approval",
        {"tools": []},
        {"tools": {"ouro.host/tools/Write": "sometimes"}},
        {"tools": {"Write": "deny"}},
    ],
)
def test_permission_config_rejects_invalid_persisted_shape(tmp_path, permissions) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps({"permissions": permissions}),
        encoding="utf-8",
    )

    with pytest.raises(
        ConfigError, match="permissions config|invalid permissions config|canonical"
    ):
        PermissionConfigManager(tmp_path).snapshot()


def test_config_permissions_combined_update_is_atomic_on_error(tmp_path, capsys) -> None:
    manager = PermissionConfigManager(tmp_path)
    before = manager.snapshot()

    code = main(
        [
            "config",
            "permissions",
            "--tool",
            "Write",
            "--policy",
            "allow",
            "--reviewer-timeout",
            "-1",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    assert code == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ConfigError"

    after = manager.snapshot()
    assert after.tools == before.tools == {}
    assert after.plugins == before.plugins == {}
    assert after.reviewer_id == before.reviewer_id
    assert after.reviewer_timeout_seconds == before.reviewer_timeout_seconds


@pytest.mark.parametrize("name", ["ListSessions", "ReadSession"])
def test_exempt_policy_rejected_but_legacy_entry_can_be_cleared(tmp_path, name):
    manager = PermissionConfigManager(tmp_path)
    key = f"ouro.host/tools/{name}"
    with pytest.raises(ConfigError, match="exempt"):
        manager.set_tool_policy(key, "deny")
    manager.config_path.parent.mkdir(exist_ok=True)
    other = "ouro.host/tools/" + ("ListSessions" if name == "ReadSession" else "ReadSession")
    policies = {"ouro.host/tools/Write": "deny", other: "ask"}
    manager.config_path.write_text(json.dumps({"permissions": {"tools": policies | {key: "ask"}}}))
    with pytest.raises(ConfigError, match="exempt"):
        manager.snapshot()
    assert (
        main(
            ["config", "permissions", "--tool", name, "--policy", "clear", "--home", str(tmp_path)]
        )
        == 0
    )
    assert manager.load_raw()["permissions"]["tools"] == policies
    manager.clear_tool_policy(other)
    assert manager.snapshot().tools == {"ouro.host/tools/Write": "deny"}


def test_permissions_reject_run_code_carrier_key(tmp_path, capsys) -> None:
    with pytest.raises(ConfigError, match="tool_execution.ptc.enabled"):
        PermissionConfigManager(tmp_path).set_tool_policy("ouro.host/tools/RunCode", "deny")

    code = main(
        [
            "config",
            "permissions",
            "--tool",
            "RunCode",
            "--policy",
            "deny",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "tool_execution.ptc.enabled" in payload["error"]

import json

from ouro.cli.main import main
from ouro.config.runtime import RuntimeSettingsResolver


def test_config_tool_execution_persists_parallel_policy(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "tool-execution",
            "--home",
            str(tmp_path),
            "--mode",
            "parallel",
            "--max-concurrency",
            "3",
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tool_execution"] == {
        "mode": "parallel",
        "max_concurrency": 3,
        "max_output_chars": 100_000,
    }
    snapshot = RuntimeSettingsResolver(tmp_path).snapshot().tool_execution
    assert snapshot.mode == "parallel"


def test_config_tool_execution_persists_output_policy(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "tool-execution",
            "--home",
            str(tmp_path),
            "--max-output-chars",
            "4096",
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tool_execution"]["max_output_chars"] == 4096


def test_config_tool_execution_rejects_invalid_concurrency(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "tool-execution",
            "--home",
            str(tmp_path),
            "--max-concurrency",
            "0",
            "--json",
        ]
    )

    assert code != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"


def test_ptc_cli_offline_identity_and_removal(tmp_path, capsys):
    from ouro.bootstrap import build_configuration

    args = ["config", "tool-execution", "--home", str(tmp_path), "--json"]
    assert (
        main(
            [
                *args,
                "--ptc-tool",
                "plan:ExitPlanMode=ptc",
                "--ptc-tool",
                "ouro.host/tools/Read=native",
            ]
        )
        == 0
    )
    ptc = json.loads(capsys.readouterr().out)["tool_execution"]["ptc"]
    assert ptc == {
        "enabled": False,
        "tools": {"plan:ExitPlanMode": True, "ouro.host/tools/Read": False},
    }
    assert main([*args, "--ptc-tool", "plan:ExitPlanMode=inherit", "--mode", "parallel"]) == 0
    assert build_configuration(tmp_path).execution.snapshot().tool_execution.ptc.tools == {
        "ouro.host/tools/Read": False
    }


def test_ptc_cli_fails_atomically_without_a_qualified_worker(tmp_path, capsys, monkeypatch):
    from ouro.adapters import monty

    args = ["config", "tool-execution", "--home", str(tmp_path), "--json"]
    monkeypatch.setattr(monty, "worker_path", lambda: tmp_path / "missing")
    assert main([*args, "--ptc", "on"]) != 0
    error = json.loads(capsys.readouterr().out)
    assert error["status"] == "failed" and "Monty" in str(error)
    assert not RuntimeSettingsResolver(tmp_path).snapshot().tool_execution.ptc.enabled
    assert main([*args, "--ptc", "off"]) == 0


def test_real_ptc_cli_enable_and_disable_preserve_overrides(tmp_path, capsys):
    import pytest

    pytest.importorskip("pydantic_monty")
    args = ["config", "tool-execution", "--home", str(tmp_path), "--json"]
    for mode in ("on", "off"):
        assert (
            main(
                [
                    *args,
                    "--ptc",
                    mode,
                    *(["--ptc-tool", "plan:ExitPlanMode=ptc"] if mode == "on" else []),
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["tool_execution"]["ptc"] == {
            "enabled": mode == "on",
            "tools": {"plan:ExitPlanMode": True},
        }


async def test_runtime_validation_is_lazy_and_strict_when_enabling(tmp_path, monkeypatch):
    import pytest

    from ouro.adapters import monty
    from ouro.bootstrap import build_configuration, build_engine
    from ouro.kernel.errors import ConfigError
    from tests.app.support import Script
    from tests.app.test_engine_extensions import session

    def missing(name):
        raise ImportError("missing package")

    monkeypatch.setattr(monty, "import_module", missing)
    async with build_engine(tmp_path):
        pass
    config = RuntimeSettingsResolver(tmp_path)
    with config.file.edit() as document:
        document["tool_execution"] = {"ptc": {"enabled": True}}
    script = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await session(engine, "go")
        run = await engine.runs.serve_one()
        assert run.termination_reason == "failed" and "Monty" in run.error
        assert not script.requests
        settings = build_configuration(tmp_path).execution
        settings.update_tool_execution(mode="parallel")
        settings.update_tool_execution(ptc_enabled=False)
    with config.file.edit() as document:
        document["tool_execution"] = {"ptc": {"enabled": "false", "tools": {"tool": 1}}}
    with pytest.raises(ConfigError):
        config.snapshot()

import json

from ouro.cli.commands.run import run_prompt
from ouro.serialization.provider import ProviderStreamEvent
from tests.cli.engine_host import engine_host


async def test_provider_error_code_survives_runtime_persistence_and_cli_json(tmp_path, capsys):
    events = [
        [
            ProviderStreamEvent(
                type="error", error="Login required.", error_code="authentication_required"
            )
        ]
    ]
    async with engine_host(tmp_path, events) as engine:
        with engine.events.observations() as observed:
            assert await run_prompt("hello", home=tmp_path, json_mode=True) == 1
            result = json.loads(capsys.readouterr().out)
            assert "events" not in result
            assert result["error_code"] == "authentication_required"
            assert result["error"] == "Login required."
            run = engine.sessions.query.get_run(result["session_id"], result["run_id"])
            assert run.checkpoint["error_code"] == result["error_code"]
            failures = []
            while not observed.empty():
                event = observed.get_nowait()
                if event.kind == "run_failed":
                    failures.append(event.payload)
            assert failures == [{"error": result["error"], "error_code": result["error_code"]}]

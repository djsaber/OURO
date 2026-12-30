"""Terminal approval prompts follow the durable suspension of the whole tool batch."""

import asyncio

import pytest

from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.tui.runtime.client import HostClient
from tests.app.support import Script, reply
from tests.app.test_engine import call
from tests.server.test_engine_server import until, windows


@pytest.mark.parametrize("approved", [False, True])
async def test_preflight_interaction_appears_with_its_durable_checkpoint(
    tmp_path, monkeypatch, approved
):
    source = tmp_path / "instructions.txt"
    source.write_text("read", encoding="utf8")
    target = tmp_path / "approved.txt"
    model = Script(
        [
            call("Write", {"path": str(target), "content": "written"}),
            call("Read", {"path": str(source)}, index=1),
            ProviderStreamEvent("done"),
        ],
        reply("Finished."),
    )
    settings = RuntimeSettingsResolver(tmp_path)
    settings.update_permissions(tool_policy=("ouro.host/tools/Write", "ask"))
    settings.update_permissions(tool_policy=("ouro.host/tools/Read", "allow"))
    entered, release = asyncio.Event(), asyncio.Event()
    async with windows(tmp_path, model) as (engine, _, client, other):
        runtime = engine.runs.pipeline.tools.runtime
        invoke = runtime._invoke

        async def hold_reader(session, tool, call, answer):
            if call.tool_name == "Read":
                entered.set()
                await release.wait()
            return await invoke(session, tool, call, answer)

        monkeypatch.setattr(runtime, "_invoke", hold_reader)
        sid = (await client.request("POST", "/v1/sessions", workspace=str(tmp_path)))["meta"][
            "session_id"
        ]
        host = HostClient(home=tmp_path, client=other)
        async with client.stream(sid) as events, asyncio.timeout(10):
            assert (await anext(events))["kind"] == "snapshot"
            await client.request(
                "POST", f"/v1/sessions/{sid}/inputs", payload={"text": "request tools"}
            )
            held = await until(events, "state", status="suspended")
            observation = await host.observe_session(sid)
            try:
                [interaction] = observation.loaded.snapshot.pending_interactions
                assert interaction.kind == "approval"
                assert (
                    engine.sessions.query.get_run(sid, held["run_id"]).suspend_reason == "approval"
                )
                assert interaction.wait_id and not entered.is_set()
                assert [c.status for c in observation.loaded.snapshot.active_tool_calls] == [
                    "waiting_approval"
                ]
                resolution = asyncio.create_task(
                    host.sessions.resolve_approval(interaction=interaction, approved=approved)
                )
                try:
                    await entered.wait()
                    assert (
                        len(
                            [
                                m
                                for m in engine.sessions.query.list_messages(sid).messages
                                if m.role == "tool_result"
                            ]
                        )
                        == 1
                    )
                finally:
                    release.set()
                result = await resolution
                assert result is not None and result.status == "completed"
                assert (target.read_text(encoding="utf8") if target.exists() else None) == (
                    "written" if approved else None
                )
                assert engine.sessions.query.get_active_tool_batch(sid, held["run_id"]) is None
            finally:
                observation.subscription.close()

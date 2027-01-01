import asyncio
import os

from ouro.server.discovery import Endpoint, publish
from ouro.tui.app import OuroTuiApp
from tests.server.test_engine_server import PausedProvider, windows


async def visible(app, pilot, text):
    async with asyncio.timeout(15):
        while (
            app.state.session.projection is None
            or app.state.session.projection.assistant_text != text
        ):
            await pilot.pause(0.02)


async def test_windows_render_the_same_live_turn_and_detach_independently(tmp_path):
    provider = PausedProvider()
    async with windows(tmp_path, provider) as (_, server, client, _):
        publish(
            tmp_path / "engine.json",
            Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""),
        )
        session = await client.request("POST", "/v1/sessions", input={"text": "Begin."})
        sid = session["meta"]["session_id"]
        await asyncio.wait_for(provider.started.wait(), 5)
        a = OuroTuiApp(home=tmp_path, resume_session_id=sid)
        b = OuroTuiApp(home=tmp_path, resume_session_id=sid)
        async with a.run_test() as first:
            await visible(a, first, "First")
            async with b.run_test() as second:
                await visible(b, second, "First")
                assert (
                    b.state.session.projection.reasoning_text
                    == a.state.session.projection.reasoning_text
                    == "Thinking"
                )
                provider.advance.set()
                await visible(b, second, "First second")
                await visible(a, first, "First second")
            assert (await client.request("GET", "/v1/sessions/" + sid))["state"][
                "status"
            ] == "running"
            provider.finish.set()
            async with asyncio.timeout(10):
                while (await client.request("GET", "/v1/sessions/" + sid))["state"][
                    "status"
                ] == "running":
                    await first.pause(0.02)
            messages = await client.request("GET", "/v1/sessions/" + sid + "/messages")
            assert messages["messages"][-1]["content"] == "First second third"


async def test_windows_observe_abort_and_approval_from_the_second_window(tmp_path):
    from ouro.config.runtime import RuntimeSettingsResolver
    from ouro.tui.workspace.conversation.history import ConversationHistory

    RuntimeSettingsResolver(tmp_path).update_permissions(tool_policy=("goal:GetGoal", "ask"))
    provider = PausedProvider()
    async with windows(tmp_path, provider) as (_, server, client, _):
        publish(
            tmp_path / "engine.json",
            Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""),
        )
        session = await client.request(
            "POST", "/v1/sessions", approval_mode="ask", input={"text": "Begin"}
        )
        sid = session["meta"]["session_id"]
        a = OuroTuiApp(home=tmp_path, resume_session_id=sid)
        b = OuroTuiApp(home=tmp_path, resume_session_id=sid)
        async with a.run_test() as first, b.run_test() as second:
            await visible(a, first, "First")
            await visible(b, second, "First")
            aborted = await b.client.sessions.abort()
            assert aborted.termination_reason == "aborted"
            async with asyncio.timeout(10):
                while a.window.has_active_run() or b.window.has_active_run():
                    await first.pause(0.02)
            await client.request(
                "POST", f"/v1/sessions/{sid}/inputs", payload={"text": "Use the tool"}
            )
            async with asyncio.timeout(10):
                while (
                    not a.state.session.projection.pending_interactions
                    or not b.state.session.projection.pending_interactions
                ):
                    await second.pause(0.02)
            [approval] = b.state.session.projection.pending_interactions
            assert a.state.session.projection.pending_interactions == (approval,)
            await b.workspace.interactions.respond(approval, True, for_session=True)
            async with asyncio.timeout(10):
                while any(
                    not any(
                        "Approved" in entry.text
                        for entry in app.query_one(ConversationHistory).entries
                    )
                    for app in (a, b)
                ):
                    await first.pause(0.02)
            assert (
                not a.state.session.projection.pending_interactions
                and not b.state.session.projection.pending_interactions
            )
            for app in (a, b):
                assert app.state.session.projection.allowed_tools == ("goal:GetGoal",)
            await second.press("slash", *"approval", "enter")
            assert b.window.choices.arguments[-1].value == "revoke goal:GetGoal"
            await a.client.sessions.revoke_tool_grant("goal:GetGoal")
            async with asyncio.timeout(10):
                while any(app.state.session.projection.allowed_tools for app in (a, b)):
                    await second.pause(0.02)
            assert [item.value for item in b.window.choices.arguments] == ["ask", "review", "auto"]
        await asyncio.wait_for(server.wait_idle(), 2)

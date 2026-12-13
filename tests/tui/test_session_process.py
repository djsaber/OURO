import asyncio
import multiprocessing
import os
from multiprocessing.connection import Connection

from ouro.server.discovery import Endpoint, publish
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from tests.server.test_engine_server import PausedProvider, windows
from tests.tui.helpers import wait_until


async def receive(connection: Connection):
    assert await asyncio.to_thread(connection.poll, 30), (
        "the other window did not reach its boundary"
    )
    return connection.recv()


def observe_in_process(home, sid, connection):
    try:
        asyncio.run(observe(home, sid, connection))
    finally:
        connection.close()


async def observe(home, sid, connection):
    app = OuroTuiApp(home=home, resume_session_id=sid)
    waiting = asyncio.Event()
    release = asyncio.Event()
    original = app.workspace.sessions.present_observation_events

    async def display(subscription, batch):
        waiting.set()
        await release.wait()
        await original(subscription, batch)

    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(
            lambda: (
                app.state.session.projection
                and app.state.session.projection.assistant_text == "First"
            ),
            pilot,
            description="process attached to live text",
        )
        app.workspace.sessions.present_observation_events = display
        connection.send((os.getpid(), app.state.session.projection.reasoning_text))
        try:
            await asyncio.wait_for(waiting.wait(), 20)
            await pilot.press("v")
            connection.send(
                (app.state.session.projection.assistant_text, app.query_one(Composer).text)
            )
            assert await receive(connection) == "catch up"
            release.set()
            await wait_until(
                lambda: app.state.session.projection.assistant_text == "First second",
                pilot,
                description="slow window caught up",
            )
            connection.send(app.state.session.projection.assistant_text)
            await wait_until(
                lambda: app.state.session.projection.activity.status == "completed",
                pilot,
                description="visible canonical run",
            )
            history = app.query_one(ConversationHistory)
            await history.wait_until_rendered()
            connection.send(
                (
                    [e.run.run_id for e in history.entries if e.run],
                    history.rendered_text,
                    app.query_one(Composer).text,
                )
            )
        finally:
            release.set()


async def test_two_process_tuis_keep_execution_and_slow_observation_independent(tmp_path):
    provider = PausedProvider()
    async with windows(tmp_path, provider) as (_, server, client, _):
        publish(
            tmp_path / "engine.json",
            Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""),
        )
        session = await client.request("POST", "/v1/sessions", input={"text": "Begin."})
        sid = session["meta"]["session_id"]
        await asyncio.wait_for(provider.started.wait(), 5)
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        observer = ctx.Process(target=observe_in_process, args=(tmp_path, sid, child))
        observer.start()
        child.close()
        try:
            app = OuroTuiApp(home=tmp_path, resume_session_id=sid)
            async with app.run_test(size=(100, 32)) as pilot:
                pid, reasoning = await receive(parent)
                assert pid != os.getpid() and reasoning == "Thinking"
                provider.advance.set()
                assert await receive(parent) == ("First", "v")
                await wait_until(
                    lambda: (
                        app.state.session.projection
                        and app.state.session.projection.assistant_text == "First second"
                    ),
                    pilot,
                    description="owner continues while peer is slow",
                )
                parent.send("catch up")
                assert await receive(parent) == "First second"
                rid = app.state.session.projection.activity.run_id
                provider.finish.set()
                run_ids, history, draft = await receive(parent)
                assert run_ids == [rid]
                assert "First second third" in history and draft == "v"
                assert provider.calls == 1
            await asyncio.to_thread(observer.join, 15)
            assert observer.exitcode == 0
        finally:
            provider.advance.set()
            provider.finish.set()
            parent.close()
            if observer.is_alive():
                observer.terminate()
                await asyncio.to_thread(observer.join, 10)

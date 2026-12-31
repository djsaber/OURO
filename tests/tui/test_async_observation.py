import asyncio
from types import SimpleNamespace

from ouro.tui.app import OuroTuiApp
from tests.tui.helpers import run_conversation, run_ready_app


async def test_switching_away_closes_tree_that_finishes_subscribing_late(
    window_client, tmp_path, monkeypatch
):
    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "initial")
    app = OuroTuiApp(client=client)
    entered, release = asyncio.Event(), asyncio.Event()
    closed = []
    tree = SimpleNamespace(close=lambda: closed.append(True))

    async def delayed_subscribe(root_session_id):
        entered.set()
        await release.wait()
        return tree

    async with run_ready_app(app) as pilot:
        await pilot.pause()
        monkeypatch.setattr(app.client.stream, "subscribe_agent_tree", delayed_subscribe)
        opening = asyncio.create_task(app.workspace.sessions.open_session(root))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await app.workspace.sessions.new_session()
        finally:
            release.set()
        await opening
        assert closed == [True]
        assert app.state.session.visible_id is None

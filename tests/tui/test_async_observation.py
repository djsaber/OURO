import asyncio
from types import SimpleNamespace

from ouro.tui.app import OuroTuiApp


async def test_switching_away_closes_tree_that_finishes_subscribing_late(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    closed = []
    tree = SimpleNamespace(close=lambda: closed.append(True))

    async def delayed_subscribe(root_session_id):
        entered.set()
        await release.wait()
        return tree

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(app.client.stream, "subscribe_agent_tree", delayed_subscribe)
        opening = asyncio.create_task(app.workspace.sessions.replace_agent_tree("old-root"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await app.workspace.sessions.replace_agent_tree(None)
        finally:
            release.set()
        assert await opening == ()
        assert closed == [True]
        assert app.state.session.tree is None

from ouro.adapters.sqlite import SQLiteStore
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.navigation import SessionNavigationPanel
from tests.tui.helpers import run_conversation, run_ready_app, wait_for_worker_group, wait_until


async def open_side_conversation(app, pilot):
    source = app.client.selection.session_id
    await pilot.press("slash", *"btw", "enter")
    await wait_for_worker_group(app, pilot, group="composer-command")
    side = app.state.session.visible_id
    assert side and side != source and app.client.selection.session_id == side
    return side


async def test_btw_from_a_side_opens_a_sibling_and_right_returns_to_main(tmp_path, window_client):
    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "Main question")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        panel = app.query_one(SessionNavigationPanel)
        composer = app.query_one(Composer)
        composer.load_text("main draft")
        await app.workspace.commands.dispatch_command("/btw")
        await wait_for_worker_group(app, pilot, group="composer-command")
        await wait_until(
            lambda: app.state.session.visible_id != root, pilot, description="first side"
        )
        side = app.state.session.visible_id
        assert composer.text == ""
        sibling = await open_side_conversation(app, pilot)
        with SQLiteStore(tmp_path) as store:
            assert store.query.get_session(sibling).lineage.source_id == root
            assert [
                m.text for m in store.query.list_messages(sibling).messages if m.role == "user"
            ] == ["Main question"]
        newest = await open_side_conversation(app, pilot)
        assert panel.visible_related_session_ids == (newest, sibling, side)
        for key, target in (
            ("alt+right", sibling),
            ("alt+right", side),
            ("alt+right", root),
            ("alt+left", side),
            ("alt+left", sibling),
            ("alt+left", newest),
        ):
            await pilot.press(key)
            await wait_until(
                lambda target=target: (
                    app.state.session.visible_id == target
                    and not app.workspace.history.node_runner.running
                ),
                pilot,
                description="main and side conversations are reachable in display order",
            )
            assert app.client.selection.session_id == panel.current_session_id == target
        await app.workspace.sessions.open_session(root)
        assert composer.text == "main draft"


async def test_side_updates_survive_unavailable_main_without_refreshing_navigation(
    tmp_path, window_client, monkeypatch
):
    from tests.tui.helpers import wait_for_observed_status

    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "question")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        side = await open_side_conversation(app, pilot)
        assert app.state.session.root_id == root

        async def offline(session_id):
            raise OSError("main session unavailable")

        monkeypatch.setattr(app.client.sessions, "session_view", offline)
        await client.request("POST", f"/v1/sessions/{side}/inputs", payload={"text": "continue"})
        await wait_for_observed_status(pilot, status="completed")
        assert app.state.session.projection.session_id == side
        assert app.state.session.root_id == root
        assert not app.state.session.observation.closed

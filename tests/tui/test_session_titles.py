import base64
from unittest.mock import Mock

import pytest

from ouro.kernel.values import new_id
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.client import HostClient
from ouro.tui.ui.widgets import BrandHeader
from tests.tui.app.providers import BlockingStreamProvider
from tests.tui.helpers import release_on_exit, run_ready_app, wait_for_events, wait_until

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)


@pytest.mark.parametrize("source", ["upload", "reference", "removed"])
async def test_first_text_titles_prepared_and_new_sessions(tmp_path, window_client, source):
    client = await window_client(tmp_path, configured=True)
    host = HostClient(lambda _status: None, client=client)
    path = tmp_path / "picture.png"
    path.write_bytes(PNG)
    await host.start()
    try:
        identity = new_id("ses")
        if source == "reference":
            attachments = await host.config.reference_files((path,))
        else:
            attachments = await host.sessions.import_attachments(
                (path,), target_id=identity, welcome_draft=True, on_error=pytest.fail
            )
            if source == "removed":
                attachments = ()
                await host.sessions.release_input_resources(identity, ())
        assert host.selection.session_id is None
        assert await client.request("GET", "/v1/sessions") == []
        first = await host.submit(
            "  Describe\n this picture  ", attachments=attachments, new_session_id=identity
        )
        assert first.run.status == "completed"
        assert first.run.session_id == identity
        initial = await host.sessions.session_view(identity)
        assert initial.title == "Describe this picture"
        assert initial.title_source == "fallback"
        second = await host.submit("Another subject")
        current = await host.sessions.session_view(second.run.session_id)
        assert current.title == "Describe this picture"
        stored = await client.request("GET", "/v1/sessions/" + identity)
        [entry] = await client.request("GET", "/v1/sessions")
        assert stored["ui"]["title"] == entry["title"] == initial.title
        assert stored["ui"]["title_source"] == entry["ui"]["title_source"] == "fallback"
    finally:
        await host.close()


async def test_visible_title_tracks_commits_while_model_is_running(
    tmp_path, window_client, monkeypatch
):
    provider = BlockingStreamProvider()
    client = await window_client(tmp_path, configured=True, wire=provider)
    app = OuroTuiApp(client=client)
    async with run_ready_app(app) as pilot, release_on_exit(provider.release):
        session = await client.request("POST", "/v1/sessions")
        sid = session["meta"]["session_id"]
        await app.workspace.sessions.open_session(sid)
        header = app.query_one(BrandHeader)
        assert header._session_title == "New conversation"
        update_header = Mock(wraps=header.set_context)
        monkeypatch.setattr(header, "set_context", update_header)
        subscription = app.state.session.observation
        await client.request(
            "POST", f"/v1/sessions/{sid}/inputs", payload={"text": "First meaningful input"}
        )
        try:
            await wait_for_events(
                provider.first_chunk_sent, pilot=pilot, description="model stream blocked"
            )
            await wait_until(
                lambda: (
                    header._session_title == app.state.session.title == "First meaningful input"
                ),
                pilot,
                description="live session title",
            )
            assert not provider.release.is_set()
            assert app.state.session.projection.session_id == sid
            assert app.state.session.observation is subscription
        finally:
            provider.release.set()
        await wait_until(
            lambda: app.state.session.projection.activity.status == "completed",
            pilot,
            description="completed model stream",
        )
        assert update_header.call_count == 1
        projection = app.state.session.projection
        await client.request(
            "PATCH", f"/v1/sessions/{sid}/ui", title="Renamed after completion", title_source="user"
        )
        await wait_until(
            lambda: header._session_title == app.state.session.title == "Renamed after completion",
            pilot,
            description="metadata-only title update",
        )
        assert app.state.session.projection is projection
        assert app.state.session.observation is subscription
        assert update_header.call_count == 2


async def test_attachment_only_session_keeps_placeholder_until_text_arrives(
    tmp_path, window_client
):
    client = await window_client(tmp_path, configured=True)
    host = HostClient(lambda _status: None, client=client)
    path = tmp_path / "picture.png"
    path.write_bytes(PNG)
    await host.start()
    try:
        identity = new_id("ses")
        attachments = await host.sessions.import_attachments(
            (path,), target_id=identity, welcome_draft=True, on_error=pytest.fail
        )
        assert await client.request("GET", "/v1/sessions") == []
        first = await host.submit("", attachments=attachments, new_session_id=identity)
        assert first.run.status == "completed"
        assert first.run.session_id == identity
        initial = await host.sessions.session_view(identity)
        assert initial.title == "New conversation"
        assert initial.title_source == "placeholder"
        second = await host.submit("Describe the picture")
        current = await host.sessions.session_view(second.run.session_id)
        assert current.title == "Describe the picture"
        assert current.title_source == "fallback"
    finally:
        await host.close()

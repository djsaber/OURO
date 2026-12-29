import asyncio
from dataclasses import replace

import pytest

from ouro.kernel.usage import UsageReport, UsageSummary
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    run_conversation,
    run_ready_app,
    visible_label,
    wait_for_workers,
)


def welcome_text(app: OuroTuiApp) -> str:
    panel = app.query_one(WelcomePanel)
    return "\n".join(
        visible_label(widget) for widget in panel.query(".welcome-value, .welcome-usage-line")
    )


async def wait_for_status_refresh(app):
    workers = [worker for worker in app.workers if worker.group == "welcome-status"]
    await wait_for_workers(app, workers, timeout=3)


async def test_welcome_is_visible_and_editable_before_status_read_finishes(
    window_client, tmp_path, monkeypatch
):
    client = await window_client(tmp_path)
    session_id = await run_conversation(client, "History", title="Selected")
    app = OuroTuiApp(client=client)
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(session_id)
        previous = app.state.status.system

        async def status():
            assert app.query_one(ConversationView).showing_welcome
            entered.set()
            await release.wait()
            return replace(previous, usage_request_count=11, skill_count=3)

        monkeypatch.setattr(app.client, "system_status", status)
        try:
            await asyncio.wait_for(app.workspace.sessions.new_session(), 2)
            await asyncio.wait_for(entered.wait(), 2)
            assert app.client.selection.session_id is None
            assert app.state.status.system == previous
            composer = app.query_one(Composer)
            assert not composer.disabled
            await pilot.press("d", "r", "a", "f", "t")
            assert composer.text == "draft"
        finally:
            release.set()
        await wait_for_status_refresh(app)
        assert app.state.status.system.usage_request_count == 11
        assert app.state.status.system.skill_count == 3
        rendered = welcome_text(app)
        assert "11 request(s)" in rendered and "3 available" in rendered
        assert composer.text == "draft"


@pytest.mark.parametrize("reenter", [False, True])
async def test_late_system_status_cannot_update_another_page_or_welcome_visit(
    window_client, tmp_path, monkeypatch, reenter
):
    client = await window_client(tmp_path)
    session_id = await run_conversation(client, "History", title="Selected")
    app = OuroTuiApp(client=client)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(session_id)

        async def status():
            nonlocal calls
            calls += 1
            captured = replace(app.state.status.system, usage_request_count=calls)
            if calls == 1:
                entered.set()
                await release.wait()
            return captured

        monkeypatch.setattr(app.client, "system_status", status)
        try:
            await app.workspace.sessions.new_session()
            await asyncio.wait_for(entered.wait(), 2)
            await app.workspace.sessions.open_session(session_id)
            previous = app.state.status.system
            if reenter:
                await app.workspace.sessions.new_session()
                await pilot.pause()
        finally:
            release.set()
        await wait_for_status_refresh(app)
        if reenter:
            assert app.state.status.system.usage_request_count == 2
            assert "2 request(s)" in welcome_text(app)
        else:
            assert app.client.selection.session_id == session_id
            assert app.state.status.system == previous


async def test_completion_during_welcome_refresh_preserves_latest_totals_and_skills(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app):

        async def status():
            captured = replace(app.state.status.system, usage_request_count=1, skill_count=3)
            entered.set()
            await release.wait()
            return captured

        async def usage():
            return UsageReport(totals=UsageSummary(requests=9))

        monkeypatch.setattr(app.client, "system_status", status)
        monkeypatch.setattr(app.client.sessions, "usage_summary", usage)
        try:
            await app.workspace.sessions.new_session()
            await asyncio.wait_for(entered.wait(), 2)
            for _ in range(8):
                await app.window.refresh_welcome_status()
        finally:
            release.set()
        await wait_for_status_refresh(app)
        assert app.state.status.system.usage_request_count == 9
        assert app.state.status.system.skill_count == 3
        rendered = welcome_text(app)
        assert "9 request(s)" in rendered and "3 available" in rendered


async def test_workspace_change_during_refresh_keeps_current_selection(
    window_client, tmp_path, monkeypatch
):
    workspace = tmp_path / "chosen"
    workspace.mkdir()
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async with run_ready_app(app):

        async def status():
            nonlocal calls
            calls += 1
            captured = replace(app.state.status.system, skill_count=3)
            if calls == 1:
                entered.set()
                await release.wait()
            return captured

        monkeypatch.setattr(app.client, "system_status", status)
        try:
            await app.workspace.sessions.new_session()
            await asyncio.wait_for(entered.wait(), 2)
            await app.workspace.commands.select_workspace(str(workspace))
        finally:
            release.set()
        await wait_for_status_refresh(app)
        assert app.state.status.system.workspace == str(workspace.resolve())
        assert app.state.status.system.skill_count == 3
        assert "3 available" in welcome_text(app)


async def test_failed_background_status_read_preserves_welcome_and_last_values(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    notifications = []
    async with run_ready_app(app) as pilot:
        previous = app.state.status.system

        async def status():
            raise OSError("temporary read failure")

        monkeypatch.setattr(app.client, "system_status", status)
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notifications.append(message))
        await app.workspace.sessions.new_session()
        await pilot.pause()
        await wait_for_status_refresh(app)
        assert app.query_one(ConversationView).showing_welcome
        assert app.state.status.system == previous
        assert not app.query_one(Composer).disabled
        assert notifications == ["Could not refresh system status: temporary read failure"]

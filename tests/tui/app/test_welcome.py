import asyncio
from pathlib import Path

import pytest

from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TuiBootstrap, TuiDailyUsage, TuiSystemStatus
from ouro.tui.terminal.startup import startup_screen_class
from ouro.tui.ui.widgets import BrandHeader
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.welcome.centered import CenteredWelcomePage
from tests.tui.app.providers import BlockingStreamProvider
from tests.tui.helpers import (
    _wait_for_welcome_render,
    run_ready_app,
    visible_label,
    wait_for_history_render,
    wait_for_observed_status,
)
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
async def test_startup_covers_welcome_until_input_and_commands_are_ready(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    startup_entered = asyncio.Event()
    release_startup = asyncio.Event()
    start = app.client.start

    async def delayed_start() -> TuiBootstrap:
        startup_entered.set()
        await release_startup.wait()
        return await start()

    app.client.start = delayed_start  # type: ignore[method-assign]

    async with app.run_test(size=(100, 32)) as pilot:
        try:
            await asyncio.wait_for(startup_entered.wait(), timeout=1)
            await pilot.pause()
            header = app.query_one(BrandHeader)
            composer = app.query_one(Composer)
            assert isinstance(app.screen, startup_screen_class())
            assert not header.display
            assert not composer.display
            assert not app.query_one(WelcomePanel).page.display
            await pilot.press("ctrl+p", "ctrl+n")
            assert isinstance(app.screen, startup_screen_class())
        finally:
            release_startup.set()
        await _wait_for_worker_group(app, pilot, group="default")
        assert not isinstance(app.screen, startup_screen_class())
        assert app.focused is composer
        assert not composer.disabled
        await pilot.press("h", "i")
        assert composer.text == "hi"


@pytest.mark.asyncio
async def test_welcome_refreshes_live_system_status_each_time_it_opens(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        manifest = tmp_path / "skills" / "live-skill" / "SKILL.md"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            "---\nname: live-skill\ndescription: Added after startup.\n---\n", encoding="utf-8"
        )
        assert app.state.status.system.skill_names == ()

        await app.workspace.sessions.show_welcome()
        welcome = await _wait_for_welcome_render(app, pilot, contains="live-skill")

        assert app.state.status.system.skill_names == ("live-skill",)
        assert isinstance(welcome.page, CenteredWelcomePage)
        assert "1 available • live-skill" in visible_label(welcome.page._system._skills)


@pytest.mark.asyncio
async def test_welcome_usage_hover_selects_day_and_previews_totals(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    status = TuiSystemStatus(
        usage_request_count=3,
        usage_input_tokens=2_000,
        usage_output_tokens=500,
        usage_cache_read_tokens=500,
        usage_daily=(
            TuiDailyUsage(
                date="2026-09-01",
                request_count=1,
                input_tokens=800,
                output_tokens=200,
                cache_read_tokens=100,
            ),
            TuiDailyUsage(
                date="2026-09-02",
                request_count=2,
                input_tokens=1_200,
                output_tokens=300,
                cache_read_tokens=400,
            ),
        ),
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        welcome = await _wait_for_welcome_render(app, pilot, contains="Commands")
        assert isinstance(welcome.page, CenteredWelcomePage)
        usage = welcome.page._usage
        usage.set_system_status(status)
        await pilot.pause()

        chart = visible_label(usage._chart)
        assert "last 2 days" in chart
        assert visible_label(usage._requests) == "3 request(s)"
        assert visible_label(usage._tokens) == "2.0K in • 500 out • 25.00% cache"

        await pilot.hover(usage._chart, offset=(0, 0))
        await pilot.pause()

        hovered_chart = visible_label(usage._chart)
        assert "2026-09-01" in hovered_chart
        assert visible_label(usage._requests) == "1 request(s)"
        assert visible_label(usage._tokens) == "800 in • 200 out • 12.50% cache"

        await pilot.hover(None, offset=(0, 31))
        await pilot.pause()

        assert "last 2 days" in visible_label(usage._chart)
        assert visible_label(usage._tokens) == "2.0K in • 500 out • 25.00% cache"


def test_welcome_usage_cache_hit_rate_is_zero_without_input_tokens() -> None:
    from ouro.tui.workspace.welcome.components import _cache_hit_rate

    assert _cache_hit_rate(100, 0) == 0.0


@pytest.mark.asyncio
async def test_first_user_message_renders_when_leaving_welcome_page(
    window_client, tmp_path: Path
) -> None:
    provider = BlockingStreamProvider()
    app = OuroTuiApp(client=await window_client(tmp_path, wire=provider, configured=True))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await _wait_until(
            lambda: app.query_one(ConversationView).showing_welcome,
            pilot,
            description="welcome page",
        )

        try:
            await pilot.press(*"first message", "enter")
            await _wait_until(
                lambda: (
                    app.state.session.projection is not None
                    and app.state.session.projection.assistant_text == "first "
                ),
                pilot,
                description="first streamed response chunk",
            )

            history = app.query_one(ConversationHistory)
            assert history.buffer.user_turns == ("first message",)
            await wait_for_history_render(pilot)
            assert "first message" in history.rendered_text
            assert not app.query_one(WelcomePanel).page.display
        finally:
            provider.release.set()
        await _wait_for_worker_group(app, pilot, group="run")
        await wait_for_observed_status(pilot, status="completed")

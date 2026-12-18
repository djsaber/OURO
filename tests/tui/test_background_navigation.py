import asyncio

from ouro.kernel.usage import UsageReport, UsageSummary
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.surface import WelcomePanel
from tests.tui.helpers import (
    run_ready_app,
)


async def test_welcome_usage_keeps_latest_totals_during_concurrent_completions(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    completed = 1

    async def summary():
        value = completed
        if not entered.is_set():
            entered.set()
            await release.wait()
        return UsageReport(totals=UsageSummary(requests=value))

    async with run_ready_app(app) as pilot:
        monkeypatch.setattr(app.client.sessions, "usage_summary", summary)
        refresh = asyncio.create_task(app.window.refresh_welcome_status())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            for count in range(2, 10):
                completed = count
                await app.window.refresh_welcome_status()
        finally:
            release.set()
        await refresh
        await pilot.pause()
        assert app.state.status.system.usage_request_count == 9
        assert app.query_one(WelcomePanel)._status.usage_request_count == 9

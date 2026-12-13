import asyncio

from ouro.kernel.usage import UsageReport, UsageSummary
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.surface import WelcomePanel
from tests.tui.helpers import (
    run_ready_app,
)


async def test_welcome_usage_coalesces_concurrent_completions_and_keeps_latest_totals(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    completed = 1

    async def summary():
        nonlocal calls
        calls += 1
        value = completed
        if calls == 1:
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
            assert calls == 1
        finally:
            release.set()
        await refresh
        await pilot.pause()
        assert calls == 2
        assert app.state.status.system.usage_request_count == 9
        assert app.query_one(WelcomePanel)._status.usage_request_count == 9

import pytest

from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from tests.tui.helpers import run_ready_app, wait_until


@pytest.mark.parametrize(
    "command", ("/navigate ", "/navigate t", "/approval a", "/workspace ", "/model ")
)
async def test_arrow_navigation_reuses_displayed_command_candidates(
    window_client, tmp_path, monkeypatch, command
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_command(command)
        popup = app.query_one(CommandPopup)
        await wait_until(
            lambda: (
                popup.display
                and popup.argument_command is not None
                and not app.workspace.completion.loading_models
            ),
            pilot,
            description="command candidates loaded",
        )
        calls = 0
        original = app.workspace.completion.argument_command

        def counted_command(name):
            nonlocal calls
            calls += 1
            return original(name)

        monkeypatch.setattr(app.workspace.completion, "argument_command", counted_command)
        await pilot.press("down", "down", "up", "up")
        assert composer.text == command
        assert calls == 0

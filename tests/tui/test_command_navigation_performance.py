from __future__ import annotations

import pytest

from ouro.tui.app import OuroTuiApp
from ouro.tui.composer.input import Composer
from ouro.tui.composer.popup import CommandPopup
from tests.tui.helpers import run_ready_app, wait_until
from tests.tui.test_history_commands import application_at


@pytest.mark.parametrize(
    "command", ("/navigate ", "/navigate t", "/approval a", "/workspace ", "/model ")
)
async def test_arrow_navigation_reuses_displayed_command_candidates(tmp_path, monkeypatch, command):
    app = OuroTuiApp(application=application_at(tmp_path))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_command(command)
        popup = app.query_one(CommandPopup)
        await wait_until(
            lambda: (
                popup.display and popup.argument_command is not None and not app._model_menu_loading
            ),
            pilot,
            description="command candidates loaded",
        )
        calls = 0
        original = app._argument_command

        def counted_command(name):
            nonlocal calls
            calls += 1
            return original(name)

        monkeypatch.setattr(app, "_argument_command", counted_command)
        await pilot.press("down", "down", "up", "up")
        assert composer.text == command
        assert calls == 0

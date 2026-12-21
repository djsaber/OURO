from datetime import UTC, datetime
from pathlib import Path

import pytest
from textual.widgets import Input, Static

from ouro.bootstrap import build_configuration
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import QueuedInput
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from tests.tui.helpers import (
    current_menu,
    run_ready_app,
    wait_for_menu_action,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen


@pytest.mark.asyncio
async def test_queued_input_previews_show_delivery_mode_and_fit_one_row_each(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    long_prompt = "first line\nsecond line " + ("queued detail " * 12) + "hidden suffix"
    inputs = (
        QueuedInput(
            mode="steer",
            input_id="queue_guide",
            created_at=datetime.now(UTC),
            payload={"text": long_prompt},
        ),
        QueuedInput(
            mode="follow_up",
            input_id="queue_follow_up",
            created_at=datetime.now(UTC),
            payload={"text": "follow next"},
        ),
    )

    async with run_ready_app(app, size=(48, 24)) as pilot:
        await pilot.pause()
        panel = app.query_one(QueuedInputPanel)
        panel.set_inputs(inputs, waiting=True)
        await pilot.pause()

        content_widget = panel.query_one("#queued-input-content", Static)
        assert content_widget.content_size.height == len(inputs)
        first, second = (content_widget.render_line(i).text for i in range(len(inputs)))
        assert all(part in first for part in ("1.", "Guide", "first line", "second line"))
        assert "hidden suffix" not in first
        assert all(part in second for part in ("2.", "Follow-up", "follow next"))


@pytest.mark.asyncio
async def test_queued_input_delivery_uses_shared_settings_menu_and_persists_mode(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        app.screen.query_one("#choice-filter", Input).value = "Queued messages"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="QUEUED MESSAGES")

        screen = current_menu(app)
        assert [choice.value for choice in screen._choices] == [
            "one_by_one",
            "all_at_once",
        ]
        assert [choice.trailing for choice in screen._choices] == [
            "Process each message separately",
            "Process waiting messages together",
        ]
        assert screen._choices[0].marker == DEFAULT_TUI_THEME.selected_choice_marker
        assert screen._choices[1].marker == ""

        assert not screen.query_one("#choice-filter", Input).display
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("enter")
        await wait_for_menu_action(pilot, screen)

        assert (
            build_configuration(tmp_path).execution.queued_input_config().consumption_mode
            == "all_at_once"
        )
        assert app.screen is screen
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="QUEUED MESSAGES")
        assert screen._choices[0].marker == ""
        assert screen._choices[1].marker == DEFAULT_TUI_THEME.selected_choice_marker

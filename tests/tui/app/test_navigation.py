from pathlib import Path
from typing import cast

import pytest

from ouro.kernel.message import MessageRecord, MessageRole
from ouro.kernel.values import now
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    command_popup_text,
    current_menu,
    run_ready_app,
    seed_child,
    wait_for_history_render,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen


@pytest.mark.asyncio
async def test_stream_updates_follow_only_while_conversation_is_at_bottom(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 24)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        for index in range(40):
            await conversation.add_command_output(f"History {index}")
        await pilot.pause()

        assert conversation.is_vertical_scroll_end is True

        conversation.scroll_to(y=0, animate=False, immediate=True)
        await pilot.pause()
        held_position = conversation.scroll_y
        await conversation.add_command_output("New streamed content while reviewing history")
        await pilot.pause()

        assert conversation.scroll_y == held_position
        assert conversation.is_vertical_scroll_end is False

        conversation.scroll_to(
            y=conversation.max_scroll_y,
            animate=False,
            immediate=True,
        )
        await pilot.pause()
        await conversation.add_command_output("New streamed content after returning to bottom")
        await pilot.pause()

        assert conversation.is_vertical_scroll_end is True


@pytest.mark.asyncio
async def test_short_conversation_starts_at_top_while_following_latest_message(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.add_user("First question")
        await conversation.append_assistant("First answer")
        await pilot.pause()

        history = conversation.query_one(ConversationHistory)
        assert conversation.scroll_y == 0
        assert history.buffer.user_lines == [0]
        assert conversation.is_vertical_scroll_end is True


def _scrollable_messages() -> tuple[MessageRecord, ...]:
    """Build a transcript tall enough to scroll inside a small terminal."""
    return tuple(
        MessageRecord(
            message_id=f"nav-{i}-{role}",
            seq=i * 2 + (1 if role == "user" else 2),
            created_at=now(),
            role=cast(MessageRole, role),
            content=text,
        )
        for i in range(15)
        for role, text in (
            ("user", f"Question {i}"),
            ("assistant", f"Answer {i} with enough detail to occupy a line"),
        )
    )


@pytest.mark.asyncio
async def test_navigate_to_top_scrolls_to_first_message(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 12)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(_scrollable_messages()))
        await wait_for_history_render(pilot)
        await pilot.pause()
        assert conversation.scroll_y > 0

        await app.workspace.commands.dispatch_command("/navigate top")
        await pilot.pause()
        assert conversation.scroll_y == 0


@pytest.mark.asyncio
async def test_navigate_to_bottom_scrolls_to_latest(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 12)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(_scrollable_messages()))
        await wait_for_history_render(pilot)
        await pilot.pause()

        conversation.scroll_home(animate=False, immediate=True)
        await pilot.pause()
        assert conversation.scroll_y == 0

        await app.workspace.commands.dispatch_command("/navigate bottom")
        await pilot.pause()
        assert conversation.scroll_y == conversation.max_scroll_y


@pytest.mark.asyncio
async def test_conversation_shortcuts_navigate_adjacent_user_messages(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 12)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(_scrollable_messages()))
        await wait_for_history_render(pilot)
        history = conversation.query_one(ConversationHistory)
        composer = app.query_one(Composer)
        composer.load_text("draft")
        composer.focus()

        conversation.scroll_home(animate=False, immediate=True)
        await pilot.pause()
        await pilot.press("alt+up")
        await pilot.pause()
        assert conversation.scroll_y == history.buffer.user_lines[0]

        await pilot.press("alt+down")
        await pilot.pause()
        assert conversation.scroll_y == history.buffer.user_lines[1]

        await pilot.press("alt+down")
        await pilot.pause()
        assert conversation.scroll_y == history.buffer.user_lines[2]

        await pilot.press("alt+up")
        await pilot.pause()
        assert conversation.scroll_y == history.buffer.user_lines[1]
        assert composer.text == "draft"

        conversation.scroll_to_user_turn(len(history.buffer.user_lines) - 1)
        await pilot.pause()
        await pilot.press("alt+down")
        await pilot.pause()
        assert conversation.scroll_y == conversation.max_scroll_y

        await pilot.press("alt+down")
        await pilot.pause()
        assert conversation.scroll_y == conversation.max_scroll_y


@pytest.mark.asyncio
async def test_navigate_to_user_message_scrolls_to_target(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 12)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(_scrollable_messages()))
        await wait_for_history_render(pilot)
        await pilot.pause()
        assert conversation.scroll_y > 0

        await app.workspace.commands.dispatch_command("/navigate #1")
        await pilot.pause()

        history = conversation.query_one(ConversationHistory)
        assert history.buffer.user_lines[0] == 0
        assert conversation.scroll_y == history.buffer.user_lines[0]


@pytest.mark.asyncio
async def test_navigate_options_list_user_messages(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 12)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(_scrollable_messages()))
        await pilot.pause()

        options = app.workspace.completion.navigate_options()
        values = [opt.value for opt in options]
        assert values[:2] == ["top", "bottom"]
        assert values[2:] == [f"#{i}" for i in range(1, 16)]


@pytest.mark.asyncio
async def test_plugin_shortcut_navigates_beneath_actions_without_stacking(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)

        for key, title in (
            ("alt+p", "PLUGINS"),
            ("alt+p", "PLUGINS"),
        ):
            await pilot.press(key)
            await _wait_for_screen(app, ChoiceScreen, title=title)
            assert app.screen is menu
            assert len(menu._page_stack) == 1
            assert sum(isinstance(screen, ChoiceScreen) for screen in app.screen_stack) == 1

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is menu


@pytest.mark.asyncio
async def test_slash_opens_filters_navigates_and_executes_command_popup(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("slash")
        await pilot.pause()

        popup = app.query_one(CommandPopup)
        assert popup.display is True
        first = popup.selected_command
        assert first is not None and first.name in command_popup_text(popup).plain

        await pilot.press("down")
        await pilot.pause()
        assert popup.selected_command is not None
        assert popup.selected_command != first

        await pilot.press("up")
        await pilot.pause()
        assert popup.selected_command == first

        await pilot.press("escape")
        assert popup.display is False
        assert app.query_one(Composer).text == "/"

        app.query_one(Composer).clear()
        await pilot.press("slash", "h")
        await pilot.pause()
        assert popup.display is True
        assert popup.selected_command is not None
        assert popup.selected_command.name == "/help"

        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        assert app.screen.navigation_id == "help"


@pytest.mark.parametrize("harness_visible", [False, True])
async def test_child_shortcuts_navigate_runs_without_user_messages(
    tmp_path, harness_visible, window_client
):
    _, child_id = seed_child(tmp_path)
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(80, 12)) as pilot:
        await app.workspace.sessions.open_session(child_id)
        await app.workspace.sessions.set_harness_messages(harness_visible)
        conversation = app.query_one(ConversationView)
        messages = tuple(
            MessageRecord(
                message_id=f"child-{index}-{role}",
                seq=index * 2 + (1 if role == "user" else 2),
                created_at=now(),
                run_id=f"run_child_{index}",
                role=role,
                content=text,
            )
            for index in range(4)
            for role, text in (
                ("user", f"Delegated task {index}"),
                ("assistant", "\n\n".join(f"Answer {index} line {n}" for n in range(12))),
            )
        )
        await conversation.load_transcript(project_transcript_entries(messages))
        await wait_for_history_render(pilot)
        await pilot.pause()
        bottom = conversation.scroll_y
        assert bottom > 0
        assert app.query_one(Composer).disabled
        await pilot.press("alt+up")
        await pilot.pause()
        previous = conversation.scroll_y
        assert previous < bottom
        await pilot.press("alt+up")
        await pilot.pause()
        assert conversation.scroll_y < previous
        await pilot.press("alt+down")
        await pilot.pause()
        assert conversation.scroll_y == previous
        assert app.query_one(Composer).disabled

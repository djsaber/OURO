import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Static

from ouro.config.plugin_settings import PluginCommandView
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TuiPluginCommandExecution
from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import BrandHeader
from ouro.tui.workspace.composer.catalog import matching_arguments
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.conversation.history import ConversationHistory
from tests.tui.helpers import (
    command_popup_text,
    current_menu,
    resize_terminal,
    run_conversation,
    run_ready_app,
    visible_label,
    wait_for_history_render,
    wait_for_menu_action,
    wait_for_plugin_command,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
async def test_fork_command_uses_inline_targets_for_full_and_user_boundary(
    tmp_path: Path,
    window_client,
) -> None:
    client = await window_client(tmp_path)
    workspace = tmp_path / "project"
    workspace.mkdir()
    source_session_id = await run_conversation(client, "fork", workspace=str(workspace))
    source = (await client.request("GET", f"/v1/sessions/{source_session_id}/messages"))["messages"]
    app = OuroTuiApp(client=client, resume_session_id=source_session_id)

    width = max(100, len(str(workspace)) + 20)
    async with run_ready_app(app, size=(width, 34), notifications=True) as pilot:
        await pilot.press("slash", *"fork", "enter")
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/fork"
        popup_text = command_popup_text(popup).plain
        assert "Full" in popup_text and "#1" in popup_text
        assert "Fork the complete current session" in popup_text
        assert "fork" in popup_text
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.client.selection.session_id == source_session_id

        await pilot.press("enter")
        await _wait_until(
            lambda: app.client.selection.session_id not in {None, source_session_id},
            pilot,
            description="fully forked session",
        )
        full_session_id = app.client.selection.session_id
        assert full_session_id is not None
        full_branch = await client.request("GET", f"/v1/sessions/{full_session_id}")
        assert full_branch["lineage"]["source_id"] == source_session_id
        assert full_branch["lineage"]["fork_message_id"] == source[-1]["message_id"]
        page = await client.request("GET", f"/v1/sessions/{full_session_id}/messages")
        assert [m["content"] for m in page["messages"]] == [m["content"] for m in source]

        await pilot.press("slash", *"fork", "enter", "down", "enter")
        await _wait_until(
            lambda: app.client.selection.session_id not in {None, full_session_id},
            pilot,
            description="user-boundary forked session",
        )
        boundary_session_id = app.client.selection.session_id
        assert boundary_session_id is not None
        boundary_branch = await client.request("GET", f"/v1/sessions/{boundary_session_id}")
        assert boundary_branch["lineage"]["source_id"] == full_session_id
        assert boundary_branch["lineage"]["fork_message_id"] is None
        page = await client.request("GET", f"/v1/sessions/{boundary_session_id}/messages")
        assert page["messages"] == []
        await _wait_until(
            lambda: app.query_one(Composer).text == "fork",
            pilot,
            description="forked user input restored",
        )
        header = app.query_one(BrandHeader)
        assert header.display
        assert str(workspace) in visible_label(header)
        assert app.query_one(Composer).has_focus is True
        assert not isinstance(app.screen, ChoiceScreen)
        assert not list(app.screen.query_one("#textual-toastrack").query("Toast"))


@pytest.mark.asyncio
async def test_fork_command_refuses_active_tui_session(
    tmp_path: Path,
    window_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("f", "o", "r", "k", "enter")
        await _wait_until(
            lambda: (
                app.client.selection.session_id is not None
                and app.state.session.projection is not None
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="source session",
        )
        source_session_id = app.client.selection.session_id
        assert source_session_id is not None
        assert app.state.session.projection is not None
        app.state.session.projection.activity = replace(
            app.state.session.projection.activity, status="running"
        )

        def unexpected_branch(_message_id: str | None = None) -> None:
            raise AssertionError("active TUI session reached the branch service")

        monkeypatch.setattr(app.client.sessions, "branch_session", unexpected_branch)
        app.window.start(partial(app.workspace.commands.fork_session, "full"), group="session-fork")
        await pilot.pause()

        assert app.client.selection.session_id == source_session_id
        assert not isinstance(app.screen, ChoiceScreen)


@pytest.mark.asyncio
async def test_root_help_groups_runtime_plugin_commands(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(
            app.client.sessions,
            "plugin_commands",
            lambda: (
                PluginCommandView(
                    command_id="dev.ouro.demo:hello",
                    plugin_id="dev.ouro.demo",
                    name="hello",
                    description="Say hello",
                    usage="<name>",
                ),
            ),
        )

        await pilot.press("f1")
        await _wait_for_screen(app, ChoiceScreen, title="KEYBOARD HELP")

        help_screen = current_menu(app)
        rendered_help = "\n".join(
            "".join(segment.text for segment in app.console.render(opt.prompt))
            for opt in help_screen.query_one("#choice-list", OptionList).options
        )
        assert "PLUGIN COMMANDS" in rendered_help
        assert "/hello" in rendered_help and "Say hello" in rendered_help

        help_screen.query_one("#choice-filter", Input).value = "@"
        await pilot.pause()
        options = help_screen.query_one("#choice-list", OptionList)
        assert [
            option.id
            for index in range(options.option_count)
            if not (option := options.get_option_at_index(index)).disabled
        ] == ["command:@file", "command:@skill", "command:@session"]
        await pilot.press("enter")
        assert app.screen is help_screen

        for key, title in (
            ("ctrl+p", "ACTIONS"),
            ("ctrl+o", "SESSION • USER"),
            ("ctrl+t", "TASKS"),
            ("ctrl+s", "SKILLS"),
            ("alt+p", "PLUGINS"),
        ):
            await pilot.press(key)
            await _wait_for_screen(app, ChoiceScreen, title=title)
            await pilot.press("f1")
            await _wait_for_screen(app, ChoiceScreen, title="KEYBOARD HELP")

        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        help_screen = current_menu(app)
        help_screen.query_one(Input).value = "New session"
        await pilot.pause()
        await pilot.press("enter")
        await wait_for_menu_action(pilot, help_screen)
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.state.session.title == "New conversation"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "data", "expected_kind", "visible_text"),
    (
        ("hello", {}, "notice", "▣ hello"),
        ("Goal: active\n```\n**literal objective**\n```", {}, "command", "**literal objective**"),
        ("", {"objective": "检查命令内容"}, "command", '"objective": "检查命令内容"'),
    ),
)
async def test_plugin_commands_complete_and_execute_through_session_gateway(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str,
    data: dict[str, str],
    expected_kind: str,
    visible_text: str,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    executed: list[tuple[str, str]] = []

    async def execute(
        selector: str, argument: str, *, on_submitted: Callable[[], None] | None = None
    ) -> TuiPluginCommandExecution:
        executed.append((selector, argument))
        if on_submitted is not None:
            on_submitted()
        return TuiPluginCommandExecution(output, data)

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(
            app.client.sessions,
            "plugin_commands",
            lambda: (
                PluginCommandView(
                    command_id="dev.ouro.demo:hello",
                    plugin_id="dev.ouro.demo",
                    name="hello",
                    description="Say hello",
                    usage="<message>",
                ),
            ),
        )
        monkeypatch.setattr(app.client.sessions, "execute_plugin_command", execute)

        await pilot.press("slash")
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        popup_text = command_popup_text(popup).plain
        assert "/hello" in popup_text
        app.query_one(Composer).clear()

        await pilot.press("slash", *"hello world", "enter")
        await wait_for_plugin_command(pilot)

        assert executed == [("hello", "world")]
        history = app.query_one(ConversationHistory)
        assert history.entries[-1].kind == expected_kind
        assert history.entries[-1].text == (
            output or json.dumps(data, ensure_ascii=False, indent=2)
        )
        await wait_for_history_render(pilot)
        assert visible_text in "\n".join(line.text for line in history.buffer.lines)
        if expected_kind == "command":
            assert history.entries[-1].created_at is None
            assert history.buffer.user_turns == ()


@pytest.mark.asyncio
async def test_abort_and_quit_commands_have_independent_lifecycles(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.tui.app.test_streaming import streaming_window

    app, _ = await streaming_window(window_client, tmp_path)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        await _wait_until(lambda: app.window.has_active_run(), pilot, description="running session")
        await app.workspace.commands.dispatch_command("/abort")
        await pilot.pause()

        await _wait_until(
            lambda: app.state.session.projection.activity.status == "aborted",
            pilot,
            description="aborted run",
        )
        assert app.is_running is True

        await app.workspace.commands.dispatch_command("/quit")
        await pilot.pause()
        assert app.is_running is False


@pytest.mark.asyncio
async def test_command_and_approval_menus_fit_resized_terminal(
    tmp_path: Path, window_client
) -> None:
    client = await window_client(tmp_path)
    sid = await run_conversation(client, "Existing conversation")
    app = OuroTuiApp(client=client, resume_session_id=sid)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await wait_for_history_render(pilot)
        composer = app.query_one(Composer)

        await resize_terminal(pilot, 80, 16)
        assert await pilot.click("#composer")
        await pilot.press("slash")
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        assert popup.region.height > 0 and popup.region in app.screen.region
        assert popup.region.bottom <= composer.region.y

        await resize_terminal(pilot, 40, 12)
        await pilot.pause()
        assert popup.region.height > 0 and popup.region in app.screen.region
        assert popup.region.bottom <= composer.region.y
        command_count = len(app.workspace.completion.command_catalog())
        for _ in range(command_count - 1):
            await pilot.press("down")
        await pilot.pause()
        assert popup.choices.selected_command is not None
        assert popup.scroll_y > 0

        composer.load_text("/approval ")
        composer.move_cursor((0, len(composer.text)))
        await pilot.pause()
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/approval"
        approval_text = command_popup_text(popup).plain
        assert all(mode in approval_text for mode in ("ask", "review", "auto"))
        assert popup.region.bottom <= composer.region.y
        assert popup.region in app.screen.region

        for _ in range(2):
            await pilot.press("down")
        await pilot.pause()
        assert popup.choices.selected_argument is not None
        assert popup.choices.selected_argument.value == "auto"

        await resize_terminal(pilot, 100, 32)
        composer.load_text("/")
        composer.move_cursor((0, 1))
        await pilot.pause()
        assert popup.region.height > 0 and popup.region in app.screen.region
        assert popup.region.bottom <= composer.region.y


@pytest.mark.asyncio
async def test_workspace_command_selects_paths_only_before_session_and_keeps_clear_available(
    tmp_path: Path,
    window_client,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    historical = tmp_path / "parent" / "historical"
    freeform = tmp_path / "custom workspace"
    rejected = tmp_path / "rejected"
    for workspace in (historical, freeform, rejected):
        workspace.mkdir(parents=True)
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    preferences.save(TuiPreferences(recent_workspaces=(str(historical.resolve()),)))
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))

    async with run_ready_app(app, size=(110, 34)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("slash", *"workspace", "enter")
        await pilot.pause()

        popup = app.query_one(CommandPopup)
        assert not isinstance(app.screen, ChoiceScreen)
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/workspace"
        assert [opt.value for opt in popup.choices.argument_command.argument_options] == [
            str(tmp_path.resolve()),
            str(historical.resolve()),
            "clear",
        ]

        await pilot.press("down", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)
        assert app.state.session.workspace == str(historical.resolve())
        assert preferences.load().recent_workspaces[:2] == (
            str(historical.resolve()),
            str(tmp_path.resolve()),
        )

        composer = app.query_one(Composer)
        for parent in (historical.parent, tmp_path):
            composer.load_text(f"/workspace {parent}")
            composer.move_cursor((0, len(composer.document.lines[0])))
            await pilot.pause()
            assert str(historical.resolve()) in [
                opt.value for opt in matching_arguments(popup.choices.argument_command, str(parent))
            ]
            assert popup.choices.selected_argument is None

            await pilot.press("enter")
            await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)
            assert app.state.session.workspace == str(parent.resolve())
            assert preferences.load().recent_workspaces[0] == str(parent.resolve())

        composer.load_text(f"/workspace {historical.parent}")
        composer.move_cursor((0, len(composer.document.lines[0])))
        await pilot.pause()
        await pilot.press("up")
        assert popup.choices.selected_argument is not None
        assert popup.choices.selected_argument.value == str(historical.resolve())
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)
        assert app.state.session.workspace == str(historical.resolve())

        composer.load_text(f"/workspace {historical.parent}")
        composer.move_cursor((0, len(composer.document.lines[0])))
        await pilot.pause()
        await pilot.press("down")
        assert popup.choices.selected_argument is not None
        assert popup.choices.selected_argument.value == str(historical.resolve())
        await pilot.press("right")
        await pilot.pause()
        assert composer.text == f"/workspace {historical}"
        assert popup.choices.selected_argument is None
        await pilot.press(*("backspace" for _ in historical.name))
        await pilot.pause()
        assert popup.choices.selected_argument is None
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)
        assert app.state.session.workspace == str(historical.parent.resolve())

        composer.load_text(f"/workspace {historical}")
        composer.move_cursor((0, len(composer.document.lines[0])))
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)
        assert app.state.session.workspace == str(historical.resolve())

        composer.load_text(f"/workspace {freeform}")
        composer.move_cursor((0, len(composer.document.lines[0])))
        await pilot.pause()
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/workspace"
        assert popup.choices.selected_argument is None
        assert not popup.display

        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)
        assert app.state.session.workspace == str(freeform.resolve())
        assert preferences.load().recent_workspaces[:4] == (
            str(freeform.resolve()),
            str(historical.resolve()),
            str(historical.parent.resolve()),
            str(tmp_path.resolve()),
        )

        composer.load_text("create the session")
        await pilot.press("enter")
        await _wait_until(
            lambda: (
                app.state.session.projection is not None
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="workspace session ready for commands",
        )
        session_id = app.client.selection.session_id
        assert session_id is not None
        session = await app.client.sessions.session_view(session_id)
        assert session.workspace == str(freeform.resolve())
        assert "/workspace" in {
            command.name for command in app.workspace.completion.command_catalog()
        }

        composer.load_text("/workspace ")
        composer.move_cursor((0, len(composer.document.lines[0])))
        await pilot.pause()
        assert (
            popup.choices.selected_argument is not None
            and popup.choices.selected_argument.value == "clear"
        )
        assert str(historical.resolve()) not in command_popup_text(popup).plain
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.input_hint is None

        await app.workspace.commands.dispatch_command(f"/workspace {rejected}")
        await pilot.pause()
        unchanged = await app.client.sessions.session_view(session_id)
        assert unchanged.workspace == str(freeform.resolve())


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ("actions", "menu"))
async def test_actions_command_opens_action_menu(
    window_client, tmp_path: Path, command: str
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("slash", *command, "enter")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")

        assert isinstance(app.screen, ChoiceScreen)
        assert visible_label(app.screen.query_one("#choice-title", Static)) == "ACTIONS"

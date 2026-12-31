from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from textual.notifications import Notify

from ouro.config.plugin_settings import PluginCommandArgumentView, PluginCommandView
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TuiPluginCommandExecution
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workspace.composer.catalog import TuiCommand, TuiCommandArgument
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from tests.tui.helpers import (
    command_popup_text,
    resize_terminal,
    run_ready_app,
    visible_label,
    wait_for_plugin_command,
    wait_for_worker_group,
    wait_until,
)


@pytest.mark.asyncio
async def test_slash_popup_loads_active_runtime_plugin_commands(
    tmp_path: Path, window_client
) -> None:
    client = await window_client(tmp_path)
    await client.request("PATCH", "/v1/plugins/goal", enabled=False)
    enabled = await client.request("PATCH", "/v1/plugins/goal", enabled=True)
    assert enabled["status"] == "active"
    goal = next(
        c for c in await client.request("GET", "/v1/plugins/commands") if c["name"] == "goal"
    )
    assert [option["value"] for option in goal["argument_options"]] == [
        "status",
        "pause",
        "resume",
        "cancel",
        "replace",
    ]
    app = OuroTuiApp(client=client)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()

        popup = app.query_one(CommandPopup)
        content = command_popup_text(popup).plain
        assert "/goal" in content


async def test_builtin_arguments_work_when_plugin_discovery_fails(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))

    def unavailable():
        raise RuntimeError("plugin catalog unavailable")

    notes = []

    def record_notification(message):
        if isinstance(message, Notify):
            notes.append(message.notification)

    async with run_ready_app(app, notifications=True, message_hook=record_notification) as pilot:
        monkeypatch.setattr(app.client.sessions, "plugin_commands", unavailable)
        composer = app.query_one(Composer)
        composer.load_command("/approval r")
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        assert popup.choices.selected_argument.value == "review"
        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="composer-command")
        assert await app.client.session_approval_mode() == "review"
        assert not any(note.title == "Could not load plugin commands" for note in notes)

        await pilot.press("slash")
        assert "/help" in command_popup_text(popup).plain
        assert any(
            note.title == "Could not load plugin commands"
            and note.message == "plugin catalog unavailable"
            for note in notes
        )
        composer.load_command("/plan status")
        await pilot.press("enter", "ctrl+g")
        assert composer.text == "/plan status"
        assert app.client.selection.session_id is None


@pytest.mark.asyncio
async def test_slash_prefix_filters_new_command_text_and_restores_existing_draft(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        draft = "Compare these two implementations"
        composer.load_text(draft)
        composer.move_cursor((0, 0))
        await pilot.pause()

        await pilot.press("slash")
        await pilot.pause()

        assert composer.text == f"/{draft}"
        assert popup.display is True

        await pilot.press(*"model")
        await pilot.pause()

        assert popup.choices.selected_command is not None
        assert popup.choices.selected_command.name == "/model"
        assert composer.text == f"/model{draft}"

        await pilot.press("enter")
        await pilot.pause()

        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/model"
        assert composer.text == f"/model {draft}"

        await pilot.press("enter")
        await pilot.pause()

        assert popup.display is False
        assert composer.text == draft

        composer.move_cursor((0, 0))
        await pilot.press("slash", *"not-a-command")
        await pilot.pause()
        assert popup.display is False

        await pilot.press("escape")
        await pilot.pause()
        assert composer.text == draft


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    (
        "/not-a-command",
        "/model 你叫什么名字",
        "/model faux/faux extra text",
        "/help extra text",
        "/plan unknown",
        "/skill missing explain this",
    ),
)
@pytest.mark.parametrize("key, mode", (("enter", "follow_up"), ("ctrl+g", "steer")))
async def test_command_popup_hides_when_no_commands_match(
    window_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, key: str, mode: str
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    submitted = []
    monkeypatch.setattr(
        app.workspace.inputs,
        "submit_run",
        lambda content, mode, *, context: submitted.append(
            (content.text, mode, content.attachments)
        ),
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press(*text)
        await pilot.pause()

        popup = app.query_one(CommandPopup)
        assert popup.display is False
        assert popup.choices.selected_command is None
        await pilot.press(key)
        await pilot.pause()
        assert submitted == [(text, mode, ())]
        assert app.query_one(Composer).text == ""


@pytest.mark.asyncio
async def test_model_command_selects_from_inline_argument_menu_after_resize(
    window_client, tmp_path: Path
) -> None:
    from ouro.config import ProviderConfigManager

    settings = ProviderConfigManager(tmp_path)
    provider = settings.create_provider(
        display_name="Local",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="http://localhost",
    )
    endpoint = settings.create_endpoint(provider.provider_id, model_id="small", make_default=True)
    route = f"{provider.provider_id}/{endpoint.endpoint_id}"
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32), notifications=True) as pilot:
        await pilot.press("slash")
        await resize_terminal(pilot, 40, 16)
        await pilot.press(*"model", "enter")
        await pilot.pause()

        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        assert not isinstance(app.screen, ChoiceScreen)
        assert composer.text == "/model "
        assert popup.display and popup.region in app.screen.region
        assert not popup.region.overlaps(composer.region)
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/model"
        assert popup.choices.selected_argument is not None
        assert popup.choices.selected_argument.value == route

        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="composer-command")
        assert composer.text == ""
        assert endpoint.model_id in visible_label(app.query_one(ActivityIndicator))
        assert app.client.draft_configuration.model == route
        assert not list(app.screen.query_one("#textual-toastrack").query("Toast"))


@pytest.mark.asyncio
@pytest.mark.parametrize("is_suggestion", (False, True))
async def test_command_selection_executes_complete_argument(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_suggestion: bool,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    executed: list[tuple[str, str]] = []

    async def execute(
        selector: str, argument: str, *, on_submitted: Callable[[], None] | None = None
    ) -> TuiPluginCommandExecution:
        executed.append((selector, argument))
        if on_submitted is not None:
            on_submitted()
        return TuiPluginCommandExecution("", {})

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(
            app.client.sessions,
            "plugin_commands",
            lambda: (
                PluginCommandView(
                    command_id="dev.ouro.plan:plan",
                    plugin_id="dev.ouro.plan",
                    name="plan",
                    description="Enter Plan mode",
                    usage="[on|off|status]",
                    argument_options=(
                        PluginCommandArgumentView(value="on", description="Enter Plan mode"),
                        PluginCommandArgumentView(value="off", description="Leave Plan mode"),
                        PluginCommandArgumentView(value="status", description="Show mode status"),
                    ),
                ),
            ),
        )
        monkeypatch.setattr(app.client.sessions, "execute_plugin_command", execute)

        catalog = app.workspace.completion.plugin_commands()
        assert catalog is not None
        monkeypatch.setattr(
            app.workspace.completion,
            "plugin_commands",
            lambda: tuple(
                replace(
                    command,
                    argument_options=tuple(
                        replace(option, is_suggestion=is_suggestion)
                        for option in command.argument_options
                    ),
                )
                for command in catalog
            ),
        )

        await pilot.press("slash", "p", "l", "a", "n", "enter")
        await pilot.pause()

        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        assert composer.text == "/plan "
        assert composer.suggestion == ""
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "/plan"
        assert popup.choices.selected_argument is not None
        assert popup.choices.selected_argument.value == "on"
        assert executed == []

        await pilot.press("down", "enter")
        await wait_for_plugin_command(pilot)
        assert composer.text == ""
        assert executed == [("plan", "off")]

        composer.load_text("/plan o")
        composer.move_cursor((0, len(composer.text)))
        await pilot.pause()
        if is_suggestion:
            assert popup.choices.selected_argument is None
        else:
            assert popup.choices.selected_argument is not None
            assert popup.choices.selected_argument.value == "on"
        assert composer.suggestion == "n"
        await pilot.press("enter")
        await wait_for_plugin_command(pilot)
        assert executed[-1] == ("plan", "o" if is_suggestion else "on")


@pytest.mark.asyncio
async def test_parameterized_command_opens_argument_menu_and_executes_selection(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    executed: list[tuple[str, str]] = []

    async def execute(
        selector: str, argument: str, *, on_submitted: Callable[[], None] | None = None
    ) -> TuiPluginCommandExecution:
        executed.append((selector, argument))
        if on_submitted is not None:
            on_submitted()
        return TuiPluginCommandExecution("", {})

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(
            app.client.sessions,
            "plugin_commands",
            lambda: (
                PluginCommandView(
                    command_id="dev.ouro.goal:goal",
                    plugin_id="dev.ouro.goal",
                    name="goal",
                    description="Control a Goal",
                    usage=(
                        "[--token-budget N] <objective> | status | pause | "
                        "resume [--token-budget N] | cancel | "
                        "replace [--token-budget N] <objective>"
                    ),
                    argument_options=(
                        PluginCommandArgumentView(
                            value="status", description="Show the current Goal"
                        ),
                        PluginCommandArgumentView(
                            value="pause", description="Pause the active Goal"
                        ),
                        PluginCommandArgumentView(
                            value="resume", description="Resume a paused Goal"
                        ),
                        PluginCommandArgumentView(
                            value="cancel", description="Cancel the current Goal"
                        ),
                        PluginCommandArgumentView(
                            value="replace",
                            description="Replace the current Goal",
                            usage="[--token-budget N] <objective>",
                        ),
                    ),
                ),
            ),
        )
        monkeypatch.setattr(app.client.sessions, "execute_plugin_command", execute)

        await pilot.press("slash", "g", "o", "a", "l", "space")
        await pilot.pause()

        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        assert composer.text == "/goal "
        assert composer.suggestion == "--token-budget N <objective>"
        assert popup.choices.argument_command is not None

        await pilot.press("left")
        await pilot.pause()
        assert composer.cursor_location == (0, len("/goal"))
        assert composer.suggestion == ""

        await pilot.press("right")
        await pilot.pause()
        assert composer.text == "/goal "
        assert composer.suggestion == "--token-budget N <objective>"

        await pilot.press("right")
        await pilot.pause()
        assert composer.text == "/goal --token-budget N <objective>"
        assert "[" not in composer.text
        assert "]" not in composer.text

        composer.load_command("/goal ")
        await pilot.pause()
        await pilot.press("p", "a", "u")
        await pilot.pause()
        assert popup.choices.selected_argument is not None
        assert popup.choices.selected_argument.value == "pause"
        assert composer.suggestion == "se"
        content = command_popup_text(popup).plain
        assert "pause" in content
        assert "status" not in content

        await pilot.press("enter")
        await wait_for_plugin_command(pilot)
        assert composer.text == ""
        assert executed == [("goal", "pause")]

        composer.load_command("/goal Explain this project")
        await pilot.pause()
        assert not popup.display
        await pilot.press("enter")
        await wait_for_plugin_command(pilot)
        assert executed[-1] == ("goal", "Explain this project")


@pytest.mark.asyncio
async def test_deleting_command_argument_updates_suggestion_in_same_edit(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    hint = "--token-budget N <objective>"

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(
            app.workspace.completion,
            "plugin_commands",
            lambda: (
                TuiCommand(
                    "/goal",
                    "Goal",
                    "Control a Goal",
                    "<objective> | replace [--token-budget N] <objective>",
                    argument_options=(
                        TuiCommandArgument(
                            "replace",
                            "Replace the current Goal",
                            "[--token-budget N] <objective>",
                        ),
                    ),
                ),
            ),
        )
        composer = app.query_one(Composer)
        composer.load_command("/goal replace")
        await pilot.pause()
        assert composer.suggestion == f" {hint}"

        expected_suggestions = (
            f"e {hint}",
            f"ce {hint}",
            f"ace {hint}",
            f"lace {hint}",
            f"place {hint}",
            f"eplace {hint}",
            "<objective>",
        )
        for expected in expected_suggestions:
            composer.action_delete_left()
            assert composer.suggestion == expected
            await pilot.pause()
            assert composer.suggestion == expected

        composer.action_delete_left()
        assert composer.suggestion == ""
        await pilot.pause()
        assert composer.text == "/goal"
        assert composer.suggestion == ""

        composer.action_delete_left()
        assert composer.suggestion == ""
        await pilot.pause()
        assert composer.text == "/goa"
        assert composer.suggestion == ""


@pytest.mark.parametrize(
    "command", ("/navigate ", "/navigate t", "/approval a", "/workspace ", "/model ")
)
async def test_arrow_navigation_preserves_command_text(window_client, tmp_path, command):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_command(command)
        popup = app.query_one(CommandPopup)
        await wait_until(
            lambda: (
                popup.display
                and popup.choices.argument_command is not None
                and not app.workspace.completion.loading_models
            ),
            pilot,
            description="command candidates loaded",
        )
        selected = popup.choices.selected_argument
        await pilot.press("down", "down", "up", "up")
        assert popup.choices.selected_argument == selected
        assert composer.text == command
        assert popup.display and app.focused is composer

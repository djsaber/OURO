from pathlib import Path

import pytest
from textual.containers import Vertical
from textual.widgets import Input, OptionList

from ouro.bootstrap import build_configuration
from ouro.config.tool_execution import ToolExecutionConfigManager
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.settings_forms import CompactionConfigurationScreen
from tests.app.support import Script, reply
from tests.tui.helpers import (
    choose_menu,
    current_menu,
    run_ready_app,
    screen_text,
    wait_for_menu_action,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen


async def test_live_tool_switches_survive_escape_without_saving_limits(window_client, tmp_path):
    pytest.importorskip("pydantic_monty")
    script = Script(reply(), reply())
    settings = ToolExecutionConfigManager(tmp_path)
    routes = {"ouro.host/tools/Read": True}
    settings.update(ptc_enabled=True, ptc_tools=routes)
    app = OuroTuiApp(client=await window_client(tmp_path, script, configured=True))
    async with run_ready_app(app) as pilot:
        await app.client.submit("Before")
        assert "RunCode" in {tool.name for tool in script.requests[0].tools}
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Tool", title="TOOL")
        parent = current_menu(app)
        await choose_menu(pilot, "Run together")
        await wait_for_menu_action(pilot, parent)
        assert settings.snapshot().mode == "parallel"
        assert "Unsaved" not in screen_text(app)
        await choose_menu(pilot, "Max at once")
        await pilot.press("ctrl+u", "9", "enter")
        assert "Unsaved" in screen_text(app)
        await choose_menu(pilot, "Execution", identity="execution", title="EXECUTION")
        menu = current_menu(app)
        assert menu._list.filtered["ptc-enabled"].trailing_badge == "ptc"
        assert "ptc:ouro.host/tools/Read" in menu._list.filtered
        await choose_menu(pilot, "ptc", identity="ptc-enabled")
        await wait_for_menu_action(pilot, menu)
        assert not settings.snapshot().ptc.enabled
        assert settings.snapshot().ptc.tools == routes
        assert menu._list.filtered["ptc-enabled"].trailing_badge == "native"
        assert not any(row.group == "PTC ROUTING" for row in menu._choices)
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")
        await wait_for_menu_action(pilot, parent)
        assert parent._list.filtered["tool-max-concurrency"].trailing == "9 tools"
        assert "Unsaved" in screen_text(app)
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await pilot.press("escape")
        assert settings.snapshot().max_concurrency == 4
        await app.client.submit("After")
        names = {tool.name for tool in script.requests[-1].tools}
        assert "RunCode" not in names and "Read" in names
        assert "<programmatic-tools>" not in script.requests[-1].system_prompt


async def test_failed_ptc_enable_keeps_saved_switch_and_draft(window_client, tmp_path, monkeypatch):
    from ouro.adapters import monty

    monkeypatch.setattr(monty, "worker_path", lambda: tmp_path / "missing")
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, notifications=True) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Tool", title="TOOL")
        await choose_menu(pilot, "Execution", identity="execution", title="EXECUTION")
        menu = current_menu(app)
        await choose_menu(pilot, "ptc")
        await wait_for_menu_action(pilot, menu)
        assert current_menu(app) is menu
        assert menu._list.filtered["ptc-enabled"].trailing_badge == "native"
        assert not any(row.group == "PTC ROUTING" for row in menu._choices)
        assert "Unsaved" not in screen_text(app)
        assert not ToolExecutionConfigManager(tmp_path).snapshot().ptc.enabled
        assert list(menu.query("Toast"))


async def test_compaction_switch_is_independent_of_unsaved_thresholds(window_client, tmp_path):
    settings = build_configuration(tmp_path).execution
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        parent = current_menu(app)
        await choose_menu(pilot, "Context compaction", title="CONTEXT COMPACTION")
        menu = current_menu(app)
        await choose_menu(pilot, "Start at usage")
        await pilot.press("ctrl+u", "0", ".", "6", "enter")
        await choose_menu(pilot, "Automatic compaction")
        await wait_for_menu_action(pilot, menu)
        assert settings.compaction_config().policy["auto_enabled"] is False
        assert settings.compaction_config().policy["trigger_ratio"] == 0.8
        # A second window can change the live switch while this form stays open.
        settings.set_auto_compaction(True)
        await choose_menu(pilot, "Save", title="ACTIONS")
        await wait_for_menu_action(pilot, parent)
        assert settings.compaction_config().policy["trigger_ratio"] == 0.6
        assert settings.compaction_config().policy["auto_enabled"] is True


@pytest.mark.asyncio
async def test_configuration_editor_restores_retained_action_menu(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        action_screen = app.screen
        action_screen.query_one("#choice-filter", Input).value = "+ mcp"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, EditableChoiceScreen, title="ADD MCP")

        assert action_screen.query_one("#choice-panel", Vertical).display is False
        assert app.screen is not action_screen
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen.query_one("#choice-filter", Input).value == "+ mcp"
        assert app.screen.query_one("#choice-panel", Vertical).display is True


@pytest.mark.asyncio
async def test_returning_from_lists_and_help_updates_recent_actions(
    window_client,
    tmp_path: Path,
) -> None:
    configuration = build_configuration(tmp_path)
    configuration.models.add_provider(
        display_name="Custom",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.invalid/v1",
    )
    skill_dir = tmp_path / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill.\n---\n",
        encoding="utf-8",
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")

        for action_label, title in (
            ("Manage providers", "PROVIDERS"),
            ("Manage skills", "SKILLS"),
            ("Keyboard help", "KEYBOARD HELP"),
        ):
            current_menu(app).query_one("#choice-filter", Input).value = action_label
            await pilot.pause()
            await pilot.press("enter")
            await _wait_for_screen(app, ChoiceScreen, title=title)
            await pilot.press("escape")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")

        assert [
            choice.label for choice in current_menu(app)._choices if choice.group == "Recent"
        ] == [
            "Keyboard help",
            "Manage skills",
            "Manage providers",
        ]
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_configuration_editors_replace_visible_parent_at_every_depth(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 42)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        action_screen = app.screen
        action_screen.query_one("#choice-filter", Input).value = "Context compaction"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, CompactionConfigurationScreen, title="CONTEXT COMPACTION")

        compaction_screen = app.screen
        assert action_screen.query_one("#choice-panel", Vertical).display is False

        compaction_screen.query_one(
            "#choice-list", OptionList
        ).highlighted = compaction_screen.query_one("#choice-list", OptionList).get_option_index(
            "compaction-model"
        )
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="COMPACTION MODEL")

        assert compaction_screen.query_one("#choice-panel", Vertical).display is False

        await pilot.press("escape")
        await _wait_for_screen(app, CompactionConfigurationScreen, title="CONTEXT COMPACTION")
        assert app.screen is compaction_screen
        assert compaction_screen.query_one("#choice-panel", Vertical).display is True

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is action_screen
        assert action_screen.query_one("#choice-panel", Vertical).display is True

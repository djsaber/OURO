from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from textual.containers import Vertical
from textual.widgets import Input, OptionList

from ouro.local_configuration import build_local_configuration
from ouro.tui.app import OuroTuiApp
from ouro.tui.features.configuration.compaction import CompactionConfigurationScreen
from ouro.tui.menus.choice import ChoiceScreen
from ouro.tui.menus.editable import EditableChoiceScreen
from tests.tui.app.support import _application
from tests.tui.helpers import run_ready_app
from tests.tui.helpers import wait_for_screen as _wait_for_screen


@pytest.mark.asyncio
async def test_configuration_editor_restores_retained_action_menu(tmp_path: Path) -> None:
    app = OuroTuiApp(home=tmp_path, application=_application(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        action_screen = app.screen
        action_screen.query_one("#choice-filter", Input).value = "+ mcp"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, EditableChoiceScreen, title="ADD MCP")

        assert action_screen in app.screen_stack
        assert action_screen.query_one("#choice-panel", Vertical).display is False
        assert app.screen is not action_screen
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is action_screen
        assert action_screen.query_one("#choice-panel", Vertical).display is True


@pytest.mark.asyncio
async def test_action_list_and_help_pages_render_once_on_the_shared_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configuration = build_local_configuration(tmp_path)
    configuration.add_provider(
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
    app = OuroTuiApp(home=tmp_path, application=_application(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = app.screen
        options = menu.query_one(OptionList)

        for action_label, title in (
            ("Manage providers", "PROVIDERS"),
            ("Manage skills", "SKILLS"),
            ("Keyboard help", "KEYBOARD HELP"),
        ):
            menu.query_one("#choice-filter", Input).value = action_label
            await pilot.pause()
            rendered_titles: list[str] = []
            refresh_options = menu._refresh_options

            def track_refresh(
                *,
                needle: str,
                preferred_value: str | None,
                preferred_position: int | None = None,
                _rendered_titles: list[str] = rendered_titles,
                _refresh_options: Callable[..., None] = refresh_options,
            ) -> None:
                _rendered_titles.append(menu.page_title)
                _refresh_options(
                    needle=needle,
                    preferred_value=preferred_value,
                    preferred_position=preferred_position,
                )

            monkeypatch.setattr(menu, "_refresh_options", track_refresh)
            await pilot.press("enter")
            await _wait_for_screen(app, ChoiceScreen, title=title)
            monkeypatch.setattr(menu, "_refresh_options", refresh_options)

            assert app.screen is menu
            assert menu.query_one(OptionList) is options
            assert rendered_titles == [title]
            assert sum(isinstance(screen, ChoiceScreen) for screen in app.screen_stack) == 1

            await pilot.press("escape")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")

        assert [choice.label for choice in menu._choices if choice.group == "Recent"] == [
            "Keyboard help",
            "Manage skills",
            "Manage providers",
        ]
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_configuration_editors_replace_visible_parent_at_every_depth(
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, application=_application(tmp_path))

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

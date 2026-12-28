import asyncio

import pytest
from textual.widgets import Input, OptionList, Static

from ouro.config.plugin_settings import InstalledPlugin, PluginActionResult
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.plugins import (
    PluginInstallScreen,
    _plugin_action_choices,
)
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import choose_menu, run_ready_app, wait_for_workers
from tests.tui.helpers import wait_for_screen as _wait_for_screen


def _detail() -> InstalledPlugin:
    return InstalledPlugin(
        name="dev.ouro.example",
        display_name="Example",
        version="1.0.0",
        description="Example plugin.",
        status="disabled",
        enabled=False,
        builtin=False,
        configuration_supported=True,
    )


def test_plugin_management_offers_lifecycle_actions_and_marks_delete_destructive() -> None:
    choices = _plugin_action_choices(_detail())
    actions = {choice.value: choice for choice in choices}
    assert actions["remove"].destructive
    assert actions["tool_policy"].trailing == "default"
    assert set(actions) == {"configure", "update", "enable", "restart", "tool_policy", "remove"}


async def test_plugin_management_updates_plugin_default_tool_policy(tmp_path, monkeypatch):
    from ouro.bootstrap import build_configuration

    app = OuroTuiApp(home=tmp_path)
    detail = _detail()

    async def plugin(_plugin_id):
        return detail

    async with run_ready_app(app, notifications=True) as pilot:
        monkeypatch.setattr(app.client.sessions, "plugin", plugin)
        menu = ChoiceScreen(title="PLUGINS", placeholder="Filter…", choices=())
        await app.push_screen(menu)
        await app.workspace.actions.plugins.manage_plugin(detail.name, menu=menu)
        assert next(c for c in menu._choices if c.value == "tool_policy").trailing == "default"

        await choose_menu(pilot, "Tool policy", title="TOOL POLICY • Example")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("deny")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGIN • Example")
        assert next(c for c in menu._choices if c.value == "tool_policy").trailing == "deny"
        assert (
            build_configuration(tmp_path).execution.permission_config().plugins[detail.name]
            == "deny"
        )

        await choose_menu(pilot, "Tool policy", title="TOOL POLICY • Example")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("default")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGIN • Example")
        assert next(c for c in menu._choices if c.value == "tool_policy").trailing == "default"
        assert (
            detail.name not in build_configuration(tmp_path).execution.permission_config().plugins
        )

        async def failed_read():
            raise ValueError("Policy file unavailable")

        monkeypatch.setattr(app.client.config, "permission_configuration", failed_read)
        await choose_menu(pilot, "Tool policy")
        assert menu.page_title.endswith("Example")
        assert any(n.message == "Policy file unavailable" for n in app._notifications)


@pytest.mark.parametrize("leave", ("stay", "back", "close"))
@pytest.mark.parametrize("failure", (False, True))
async def test_plugin_delete_prevents_duplicate_requests_and_respects_navigation(
    tmp_path, monkeypatch, leave, failure
):
    app = OuroTuiApp(home=tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def plugin(_plugin_id):
        return _detail()

    async def plugins():
        return ()

    async def remove(action, plugin_id):
        assert action == "remove"
        calls.append(plugin_id)
        entered.set()
        await release.wait()
        if failure:
            raise OSError("Plugin removal failed")

    async with run_ready_app(app) as pilot:
        monkeypatch.setattr(app.client.sessions, "plugin", plugin)
        monkeypatch.setattr(app.client.sessions, "plugins", plugins)
        monkeypatch.setattr(app.client.sessions, "plugin_operation", remove)
        menu = ChoiceScreen(title="ROOT", placeholder="Filter…", choices=(Choice("root", "Root"),))
        await app.push_screen(menu)
        menu.push_page(
            title="PLUGINS", placeholder="Filter…", choices=(Choice("plugin", "Example"),)
        )
        await app.workspace.actions.plugins.manage_plugin(_detail().name, menu=menu)
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("remove")
        await pilot.press("enter")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE PLUGIN")
        await pilot.press("down", "enter")
        await asyncio.wait_for(entered.wait(), timeout=2)
        try:
            await pilot.pause()
            assert app.screen is menu
            await pilot.press("enter")
            assert calls == [_detail().name]
            if leave != "stay":
                await pilot.press("escape")
                assert menu._title == "PLUGINS"
                if leave == "close":
                    await pilot.press("escape", "escape")
                    assert app.screen is not menu
                else:
                    await pilot.press(*"Example")
        finally:
            release.set()
        await wait_for_workers(
            app, [worker for worker in app.workers if worker.group.startswith("choice-")]
        )
        await pilot.pause()
        if leave == "close":
            assert app.screen is not menu
        else:
            expected_title = "PLUGIN • Example" if failure and leave == "stay" else "PLUGINS"
            assert app.screen is menu and menu._title == expected_title
            assert menu.query_one(Input).value == ("Example" if leave == "back" else "")
            assert menu.progress.timer is None


@pytest.mark.parametrize("compatible", (True, False))
async def test_plugin_update_reports_its_result_in_the_menu(tmp_path, monkeypatch, compatible):
    app = OuroTuiApp(home=tmp_path)
    detail = _detail()
    updates = []

    async def plugin(_plugin_id):
        return detail

    async def update(draft, *, owner):
        updates.append((owner, draft.source))
        if not compatible:
            raise ValueError("Incompatible plugin [v2]")
        detail.version = "2.0.0"
        return PluginActionResult(plugin_id=owner, status="disabled")

    async with run_ready_app(app, notifications=True) as pilot:
        monkeypatch.setattr(app.client.sessions, "plugin", plugin)
        monkeypatch.setattr(app.client.sessions, "install_plugin", update)
        menu = ChoiceScreen(title="PLUGINS", placeholder="Filter…", choices=())
        await app.push_screen(menu)
        await app.workspace.actions.plugins.manage_plugin(detail.name, menu=menu)
        await choose_menu(pilot, "Update", title="UPDATE PLUGIN")
        form = app.screen
        assert isinstance(form, PluginInstallScreen)
        await pilot.press("enter", *"next-version", "enter")
        await choose_menu(pilot, "Update")
        await wait_for_workers(app, [w for w in app.workers if w.group.startswith("choice-")])
        await pilot.pause()
        assert app.screen is menu and updates == [(detail.name, "next-version")]
        if compatible:
            assert "2.0.0" in str(menu.query_one("#choice-description", Static).content)
        else:
            toast = menu.query_one("#textual-toastrack").query_one("Toast")
            assert toast.has_class("-error") and "Incompatible plugin [v2]" in toast.render().plain
            conversation = app.query_one(ConversationView)
            assert conversation.showing_welcome
            assert not conversation.query_one(ConversationHistory).entries

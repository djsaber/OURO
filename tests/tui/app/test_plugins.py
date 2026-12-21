from pathlib import Path

import pytest
from textual.widgets import Input, OptionList

from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.plugins import PluginInstallScreen
from ouro.tui.workspace.conversation.history import ConversationHistory
from tests.tui.helpers import run_ready_app, visible_label, wait_until
from tests.tui.helpers import wait_for_screen as _wait_for_screen


@pytest.mark.asyncio
async def test_plugin_message_event_renders_non_harness_user_input(
    window_client,
    tmp_path: Path,
) -> None:
    from tests.tui.helpers import StreamInput

    client = await window_client(tmp_path, provider=StreamInput())
    sid = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        result = await client.request(
            "POST", f"/v1/sessions/{sid}/commands/goal", argument="Ship through Goal"
        )
        assert not result["is_error"]
        history = app.query_one(ConversationHistory)
        await wait_until(
            lambda: history.buffer.user_turns == ("Ship through Goal",),
            pilot,
            description="goal command input",
        )
        page = await client.request("GET", f"/v1/sessions/{sid}/messages")
        assert any(
            m["role"] == "harness" and m["meta"].get("semantic_tag") == "goal-create"
            for m in page["messages"]
        )
        assert [(e.kind, e.text) for e in history.entries if e.kind in {"user", "harness"}] == [
            ("user", "Ship through Goal")
        ]


@pytest.mark.asyncio
async def test_plugin_install_failure_uses_error_toast_without_changing_conversation(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34), notifications=True) as pilot:
        await pilot.pause()
        history = app.query_one(ConversationHistory)
        entries_before = history.entries

        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        app.screen.query_one("#choice-filter", Input).value = "+ plugin"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, PluginInstallScreen, title="INSTALL PLUGIN")

        install_screen = app.screen
        options = install_screen.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("plugin-source")
        options.focus()
        await pilot.press("enter", *"missing-plugin-source", "enter")
        await pilot.pause()
        options.highlighted = options.get_option_index("plugin-install")
        options.focus()
        await pilot.press("enter")
        await wait_until(
            lambda: bool(app.screen.query("#textual-toastrack Toast")),
            pilot,
            description="plugin installation error toast",
        )

        toast = app.screen.query_one("#textual-toastrack Toast")
        assert toast.has_class("-error")
        assert "Could not install the plugin" in visible_label(toast)
        assert "plugin source does not exist" in visible_label(toast)
        assert history.entries == entries_before
        assert "plugin source does not exist" not in history.rendered_text

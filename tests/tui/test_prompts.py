from functools import partial

from textual import events
from textual.app import App
from textual.notifications import Notify
from textual.widgets import Input, OptionList

from ouro.bootstrap import build_configuration
from ouro.config.prompts import PromptConfigManager, PromptDraft, PromptEntry
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.prompts import PromptEntryScreen
from tests.tui.helpers import (
    choose_menu,
    run_ready_app,
    screen_text,
    wait_for_menu_action,
    wait_for_screen,
)


async def test_prompt_editor_requires_content_and_preserves_multiline_and_cancel():
    app = App()
    results = []
    async with app.run_test(size=(80, 24)) as pilot:
        form = PromptEntryScreen("addition")
        app.push_screen(form, callback=results.append)
        await pilot.pause()
        assert form.query_one(OptionList).get_option("save").disabled
        assert all(choice.value != "id" for choice in form._choices)
        assert not form.query_one(Input).display
        form.query_one(OptionList).highlighted = form.query_one(OptionList).get_option_index("text")
        await pilot.pause()
        await pilot.press("enter", "a", "ctrl+enter", "b", "enter")
        assert form.values["text"] == "a\nb"
        save = next(choice for choice in form._choices if choice.value == "save")
        assert not save.disabled
        assert save.trailing == ""
        await pilot.press("enter")
        form.post_message(events.Paste("\r\n中文"))
        await pilot.pause()
        await pilot.press("escape")
        assert form.values["text"] == "a\nb"
        form.query_one(OptionList).highlighted = form.query_one(OptionList).get_option_index("save")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
    assert results[0] == PromptDraft(text="a\nb")


async def test_prompt_actions_manage_order_activation_edit_and_delete(window_client, tmp_path):
    facade = build_configuration(tmp_path)
    for kind, entry in (
        ("replacement", PromptEntry(id="base", text="Base", enabled=True)),
        ("replacement", PromptEntry(id="other", text="Other")),
        (
            "addition",
            PromptEntry(id="first", description="First annotation", text="First", enabled=True),
        ),
        ("addition", PromptEntry(id="last", text="Last", enabled=True)),
    ):
        facade.execution.save_prompt(
            kind,
            PromptDraft.model_validate(entry.model_dump(exclude={"id"})),
        )
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        choose = partial(choose_menu, pilot)

        await pilot.press("ctrl+p")
        await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose("Prompts", title="PROMPTS")
        menu = app.screen
        assert any(c.label == "First annotation" for c in app.screen._choices)
        await choose("other", title="PROMPT · Other")
        choices = {choice.value: choice for choice in app.screen._choices}
        assert choices["edit"].label == "Edit"
        assert choices["delete"].label == "Delete"
        assert choices["delete"].destructive
        assert choices["toggle"].description == ("Enabling overrides OURO's default system prompt.")
        await choose("Enable", title="PROMPTS")
        config = PromptConfigManager(tmp_path).snapshot().config
        assert [p.enabled for p in config.replacements] == [False, True]
        await choose("other", title="PROMPT · Other")
        await choose("Edit", title="EDIT ASSISTANT BEHAVIOR")
        assert "Enabling overrides OURO's default system prompt." in screen_text(app)
        await choose("Enabled")
        assert "Enabling overrides" not in screen_text(app)
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="PROMPT · Other")
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="PROMPTS")
        await choose("last", title="PROMPT · Last")
        await choose("Move up", title="PROMPTS")
        assert (
            PromptConfigManager(tmp_path).snapshot().config.additional_system_prompt
            == "Last\n\nFirst"
        )
        await choose("First annotation", title="PROMPT · First annotation")
        await choose("Edit", title="EDIT ADDITIONAL GUIDANCE")
        assert isinstance(app.screen, PromptEntryScreen)
        await choose("Content")
        await pilot.press("ctrl+u", "n", "ctrl+enter", "e", "enter")
        await choose("Save", title="PROMPTS")
        await wait_for_menu_action(pilot, menu)
        assert PromptConfigManager(tmp_path).snapshot().config.additions[1].text == "n\ne"
        await choose("last", title="PROMPT · Last")
        await choose("Disable", title="PROMPTS")
        assert PromptConfigManager(tmp_path).snapshot().config.additional_system_prompt == "n\ne"
        await choose("last", title="PROMPT · Last")
        await choose("Delete", title="CONFIRM DELETE PROMPT")
        assert isinstance(app.screen, ConfirmationScreen)
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="PROMPT · Last")
        assert len(PromptConfigManager(tmp_path).snapshot().config.additions) == 2
        await choose("Delete", title="CONFIRM DELETE PROMPT")
        await pilot.press("down", "enter")
        await wait_for_screen(app, ChoiceScreen, title="PROMPTS")
        assert len(PromptConfigManager(tmp_path).snapshot().config.additions) == 1
        await pilot.press("escape", "escape")


async def test_prompt_creation_and_editing(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    facade = build_configuration(tmp_path)
    notes = []

    def record_notification(message):
        if isinstance(message, Notify):
            notes.append(message.notification)

    async with run_ready_app(
        app, size=(80, 24), notifications=True, message_hook=record_notification
    ) as pilot:
        choose = partial(choose_menu, pilot)

        await pilot.press("ctrl+p")
        await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose("Prompts", title="PROMPTS")
        menu = app.screen
        assert [choice.label for choice in menu._choices] == ["+ prompt", "+ prompt"]
        app.screen.query_one(Input).value = "+"
        await pilot.pause()
        await pilot.press("right", "enter")
        await wait_for_screen(app, ChoiceScreen, title="ADD ADDITIONAL GUIDANCE")
        assert isinstance(app.screen, PromptEntryScreen)
        assert all(choice.value != "id" for choice in app.screen._choices)
        await choose("Content")
        await pilot.press("h", "i", "enter")
        await choose("Enabled")
        assert (
            next(
                choice for choice in app.screen._choices if choice.value == "enabled"
            ).enabled_state
            is True
        )
        await choose("Save", title="PROMPTS")
        await wait_for_menu_action(pilot, menu)
        config = facade.execution.system_prompt().config
        assert len(config.additions) == 1
        entry_id = config.additions[0].id
        assert entry_id.startswith("prompt_")
        assert config.additions[0].text == "hi"
        await choose("hi", title="PROMPT · hi")
        await choose("Edit", title="EDIT ADDITIONAL GUIDANCE")
        await choose("Content")
        await pilot.press("ctrl+u", "x", "enter")
        await choose("Save", title="PROMPTS")
        await wait_for_menu_action(pilot, menu)
        assert facade.execution.system_prompt().config.additions[0].text == "x"
        await choose("x", title="PROMPT · x")
        await choose("Disable", title="PROMPTS")
        assert facade.execution.system_prompt().config.additional_system_prompt == ""
        await pilot.press("escape", "escape")

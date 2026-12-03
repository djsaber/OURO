import asyncio
from dataclasses import replace

import pytest
from rich.text import Text
from textual import events
from textual._xterm_parser import XTermParser
from textual.app import App
from textual.widgets import Input, OptionList, Static

from ouro.tui.menus.editable import EditableChoiceScreen
from ouro.tui.menus.inline_editor import MultilineEditableChoiceScreen, multiline_edit_prompt
from ouro.tui.menus.models import Choice
from ouro.tui.theme import DEFAULT_TUI_THEME
from tests.tui.helpers import resize_terminal, wait_for_menu_action, wait_until


@pytest.mark.parametrize("placeholder", (None, "Filter…"))
@pytest.mark.parametrize("action", ("type", "cancel", "close"))
async def test_pending_inline_save_preserves_new_edits_and_respects_close(action, placeholder):
    entered, release = asyncio.Event(), asyncio.Event()
    choices = (Choice("name", "Name", edit_value=""),)

    async def save(field, value):
        entered.set()
        await release.wait()
        return (replace(choices[0], edit_value=value),)

    form = EditableChoiceScreen(
        title="SETTINGS", placeholder=placeholder, choices=choices, on_save=save
    )
    app = App()
    async with app.run_test() as pilot:
        await app.push_screen(form)
        await pilot.press("enter", *"saved", "enter")
        await asyncio.wait_for(entered.wait(), timeout=2)
        try:
            assert form._spinner_timer is None
            assert not form.query_one("#choice-hint", Static).content.startswith(
                DEFAULT_TUI_THEME.spinner_frames
            )
            await pilot.press(*" later" if action == "type" else ("escape",))
            if action == "close":
                await pilot.press("escape")
                assert app.screen is not form
        finally:
            release.set()
        await wait_for_menu_action(pilot, form)
        await pilot.pause()
        if action == "close":
            assert app.screen is not form
        else:
            assert form._choices[0].edit_value == "saved"
            if action == "type":
                assert form._edit_text == "saved later"
                assert form._editing_value == "name"
                await pilot.press("escape")
            else:
                assert form._editing_value is None
            await pilot.press("enter")
            assert form._edit_text == "saved"


async def test_long_inline_value_remains_editable_after_resize():
    value = "begin-" + "思考" * 80 + "-end"
    choices = (Choice("value", "Value", edit_value=value),)
    saved = []

    async def save(_field, text):
        saved.append(text)
        return choices

    app = App()
    async with app.run_test(size=(64, 24)) as pilot:
        form = EditableChoiceScreen(
            title="SETTINGS", choices=choices, on_save=save, placeholder=None
        )
        await app.push_screen(form)
        options = form.query_one(OptionList)
        await pilot.press("enter", "end", "!")
        assert "-end!" in options.get_option("value").prompt.plain
        await pilot.press("home", "x")
        assert "xbegin-" in options.get_option("value").prompt.plain
        await resize_terminal(pilot, 42, 18)
        await pilot.press("end", "y")
        assert "-end!y" in options.get_option("value").prompt.plain
        await pilot.press("enter")
        await wait_for_menu_action(pilot, form)
        assert saved == ["x" + value + "!y"]


async def test_empty_single_line_editor_bounds_placeholder_through_typing_and_resize():
    choices = (
        Choice("json", "Settings (JSON)", edit_value="", edit_placeholder="Example: 示例\n" * 40),
    )

    async def save(_field, _value):
        return choices

    app = App()
    async with app.run_test(size=(70, 24)) as pilot:
        form = EditableChoiceScreen(
            title="SETTINGS", placeholder="Filter…", choices=choices, on_save=save
        )
        await app.push_screen(form)
        await pilot.pause()
        await pilot.press("enter")
        options = form.query_one(OptionList)

        async def assert_single_line():
            await pilot.pause()
            prompt = options.get_option("json").prompt
            assert isinstance(prompt, Text)
            assert prompt.cell_len <= form._editor_width()
            assert (
                options._get_visual(options.get_option("json")).get_height(
                    options.styles, form._editor_width()
                )
                == 1
            )

        await assert_single_line()
        await pilot.press("{")
        await assert_single_line()
        await pilot.press("ctrl+u")
        await resize_terminal(pilot, 30, 18)
        await wait_until(
            lambda: options.get_option("json").prompt.cell_len <= form._editor_width(),
            pilot,
            description="placeholder fits the resized editor",
        )
        await assert_single_line()
        assert "Example:" in options.get_option("json").prompt.plain


async def test_reusable_multiline_form_preserves_newlines_across_save_reopen_and_cancel():
    saved = {}
    choices = (
        Choice("instruction", "Instruction", edit_value="", edit_lines=3),
        Choice("title", "Title", edit_value=""),
    )

    async def save(field, value):
        nonlocal choices
        saved[field] = value
        choices = tuple(
            replace(choice, edit_value=value, trailing=value.split("\n", 1)[0])
            if choice.value == field
            else choice
            for choice in choices
        )
        return choices

    app = App()
    async with app.run_test(size=(80, 24)) as pilot:
        form = MultilineEditableChoiceScreen(
            title="INLINE FORM", placeholder="Filter fields…", choices=choices, on_save=save
        )
        app.push_screen(form)
        await pilot.pause()
        await pilot.press("enter", "a", "ctrl+enter", "b")
        assert form._edit_text == "a\nb"
        for event in XTermParser().feed("\n"):
            app.post_message(event)
        await pilot.pause()
        await pilot.press("c")
        assert form._edit_text == "a\nb\nc"
        options = form.query_one(OptionList)
        prompt = options.get_option("instruction").prompt
        assert [line.rstrip() for line in prompt.plain.splitlines()] == ["a", "b", "c"]
        await pilot.press("home", "backspace")
        assert form._edit_text == "a\nbc"
        await pilot.press("ctrl+enter", "enter")
        assert saved == {"instruction": "a\nb\nc"}
        assert form._editing_value is None
        assert len(app.console.render_lines(options.get_option("instruction").prompt)) == 1
        await pilot.press("enter")
        assert form._edit_text == saved["instruction"]
        form.post_message(events.Paste("\r\nd\ne\nf"))
        await pilot.pause()
        assert form._edit_text == "a\nb\nc\nd\ne\nf"
        assert len(options.get_option("instruction").prompt.plain.split("\n")) == 3
        await resize_terminal(pilot, 42, 18)
        await pilot.pause()
        assert "f" in options.get_option("instruction").prompt.plain
        await pilot.press("escape")
        assert saved == {"instruction": "a\nb\nc"}
        form.query_one(Input).value = "Title"
        await pilot.pause()
        await pilot.press("enter")
        form.post_message(events.Paste("one\r\ntwo"))
        await pilot.pause()
        await pilot.press("ctrl+enter", "ctrl+j")
        assert form._edit_text == "one two"
        assert "title" not in saved
        await pilot.press("enter")
        assert saved["title"] == "one two"


@pytest.mark.parametrize(
    "value", ["", "\n\n\n", "first\nsecond\nthird\nfourth", "wide 思考" * 20, "a\t\nb"]
)
def test_multiline_viewport_keeps_three_rows_and_cursor_visible(value):
    first_row = 0
    for width in (20, 9, 40):
        for cursor in (len(value), 0, len(value) // 2):
            prompt, first_row = multiline_edit_prompt(
                value,
                cursor=cursor,
                width=width,
                height=3,
                first_row=first_row,
                cursor_style="reverse",
            )
            lines = prompt.plain.split("\n")
            assert len(lines) == 3
            assert all(Text(line).cell_len <= width for line in lines)
            cursor_spans = [span for span in prompt.spans if "reverse" in str(span.style)]
            assert len(cursor_spans) == 1
            assert cursor_spans[0].end == cursor_spans[0].start + 1

import asyncio

from rich.console import Console
from textual.app import App
from textual.widgets import OptionList

from ouro.tui.ui.form import FieldSpec, FormScreen
from ouro.tui.ui.menu_parts import Choice
from tests.tui.helpers import screen_text, wait_for_menu_action


async def test_consecutive_switches_finish_in_order_without_becoming_form_edits():
    app = App()
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writes = []

    async def first(enabled):
        started.set()
        await release.wait()
        writes.append(("first", enabled))

    async def second(enabled):
        writes.append(("second", enabled))
        finished.set()

    form = FormScreen(
        title="SETTINGS",
        fields=(
            FieldSpec("first", "First", kind="toggle", on_toggle=first),
            FieldSpec("second", "Second", kind="toggle", on_toggle=second),
        ),
    )
    async with app.run_test() as pilot:
        await app.push_screen(form)
        items = form.query_one(OptionList)
        async with asyncio.timeout(5):
            items.action_select()
            await started.wait()
            items.highlighted = 1
            items.action_select()
            release.set()
            await finished.wait()
        await pilot.pause()
        assert writes == [("first", True), ("second", True)]
        assert form.toggles == dict(writes)
        assert form.draft() == {}
        assert "Unsaved" not in screen_text(app)


async def test_unsaved_marker_tracks_text_toggles_undo_and_cancel():
    app = App()
    result = []
    form = FormScreen(
        title="EDIT ADDITIONAL GUIDANCE",
        fields=(FieldSpec("name", "Name"), FieldSpec("active", "Active", kind="toggle")),
        values={"name": "A"},
    )
    async with app.run_test(size=(64, 20)) as pilot:
        await app.push_screen(form, callback=result.append)
        await pilot.pause()
        assert "Unsaved" not in screen_text(app)
        await pilot.press("enter", "x")
        assert "Unsaved" in screen_text(app)
        await pilot.resize_terminal(32, 20)
        await pilot.pause()
        assert "Unsaved" in screen_text(app)
        await pilot.resize_terminal(64, 20)
        await pilot.pause()
        assert "EDIT ADDITIONAL GUIDANCE" in screen_text(app)
        await pilot.press("escape")
        assert "Unsaved" not in screen_text(app)
        await pilot.press("down", "enter")
        assert "Unsaved" in screen_text(app)
        await pilot.press("enter")
        assert "Unsaved" not in screen_text(app)
        await pilot.press("up", "enter", "x", "enter")
        assert "Unsaved" in screen_text(app)
        await pilot.press("escape")
        assert result == [None]


async def test_conditional_fields_submit_only_visible_typed_values():
    app = App()
    result = []
    form = FormScreen(
        title="Settings",
        fields=(
            FieldSpec(
                "mode",
                "Mode",
                kind="select",
                options=(Choice("basic", "Basic"), Choice("advanced", "Advanced")),
            ),
            FieldSpec("enabled", "Enable", kind="toggle"),
            FieldSpec(
                "data", "Data", kind="json", visible_when=lambda f: f.values["mode"] == "advanced"
            ),
            FieldSpec(
                "count",
                "Count",
                number="integer",
                visible_when=lambda f: f.toggles.get("enabled", False),
            ),
        ),
        values={"mode": "basic", "data": '{"key":1}', "count": "3"},
    )
    async with app.run_test() as pilot:
        await app.push_screen(form, callback=result.append)
        items = form.query_one(OptionList)
        assert [row.id for row in items.options if row.id] == ["mode", "enabled", "save"]
        await pilot.press("enter")
        assert "Basic" in screen_text(app)
        assert "Advanced" in screen_text(app)
        await pilot.press("down", "escape")
        await wait_for_menu_action(pilot, form)
        assert form.values["mode"] == "basic"
        await pilot.press("enter", "down", "enter")
        await wait_for_menu_action(pilot, form)
        await pilot.press("down", "enter")
        await wait_for_menu_action(pilot, form)
        assert [row.id for row in items.options if row.id] == [
            "mode",
            "enabled",
            "data",
            "count",
            "save",
        ]
        await pilot.press("down", "down", "down", "enter")
        await pilot.pause()
        assert result == [{"mode": "advanced", "enabled": True, "data": {"key": 1}, "count": 3}]


async def test_invalid_json_and_numbers_disable_save_until_corrected():
    app = App()
    form = FormScreen(
        title="Settings",
        fields=(
            FieldSpec("data", "Data", kind="json"),
            FieldSpec("count", "Count", number="integer"),
        ),
        values={"data": "[", "count": "invalid"},
    )
    async with app.run_test() as pilot:
        await app.push_screen(form)
        items = form.query_one(OptionList)
        save = items.get_option("save")
        assert save.disabled
        assert "Data must be valid JSON" in form.rows()[-1].trailing
        await pilot.press("enter", "ctrl+u", "1", "enter")
        await wait_for_menu_action(pilot, form)
        assert "Count must be an integer" in form.rows()[-1].trailing
        await pilot.press("down", "enter", "ctrl+u", "2", "enter")
        await wait_for_menu_action(pilot, form)
        assert items.get_option("save") is save
        assert not save.disabled


async def test_masked_edits_are_local_and_escape_cancels_before_dismissal():
    values = {"secret": "private", "other": "kept"}
    app = App()
    result = []
    form = FormScreen(
        title="Settings",
        fields=(FieldSpec("secret", "Key", kind="masked"), FieldSpec("other", "Name")),
        values=values,
    )
    async with app.run_test() as pilot:
        await app.push_screen(form, callback=result.append)
        items = form.query_one(OptionList)
        other = items.get_option("other")
        console = Console(width=80)
        for keys in ((), ("enter", "ctrl+u", *"secret"), ("escape",)):
            if keys:
                await pilot.press(*keys)
            rendered = "".join(
                segment.text for segment in console.render(items.get_option("secret").prompt)
            )
            assert "private" not in rendered and "secret" not in rendered
            assert items.get_option("other") is other
        assert app.screen is form and form.values == values
        await pilot.press("down", "enter", "x", "enter", "escape")
        await pilot.pause()
        assert result == [None]
        assert values["other"] == "kept"

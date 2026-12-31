from textual.app import App

from ouro.tui.workspace.composer.catalog import TuiCommand, TuiCommandArgument
from ouro.tui.workspace.composer.popup import CommandPopup
from tests.tui.helpers import resize_terminal, screen_text


class PopupApp(App):
    CSS = """
    CommandPopup {height: auto; max-height: 14; padding: 1 2; overflow-y: hidden;}
    #command-popup-heading {dock: top; height: 1;}
    #command-popup-content {width: 100%; height: auto;}
    """

    def compose(self):
        yield CommandPopup()


async def test_large_menu_keeps_selection_visible_after_resize_and_wraparound():
    arguments = tuple(TuiCommandArgument(f"file-{index:05}.txt", "") for index in range(10000))
    app = PopupApp()
    async with app.run_test(size=(100, 32)) as pilot:
        popup = app.query_one(CommandPopup)
        popup.show_arguments(TuiCommand("@file", "Files", ""), arguments, heading="Files")
        await pilot.pause()
        await resize_terminal(pilot, 44, 22)
        assert popup.choices.selected_argument == arguments[0]
        for offset, expected in ((-1, 9999), (1, 0), (50, 50), (-25, 25)):
            popup.navigate(offset)
            await pilot.pause()
            assert popup.choices.selected_argument == arguments[expected]
            visible = screen_text(app)
            assert "Files" in visible
            assert arguments[expected].display_label in visible


async def test_menu_rows_keep_wide_and_multiline_filenames_readable():
    arguments = (
        TuiCommandArgument("宽名字", "description"),
        TuiCommandArgument("n\na\tme", "description"),
        TuiCommandArgument("long" * 100, ""),
    )
    app = PopupApp()
    async with app.run_test(size=(44, 22)) as pilot:
        popup = app.query_one(CommandPopup)
        popup.show_arguments(TuiCommand("@file", "Files", ""), arguments[:2])
        await pilot.pause()
        rows = screen_text(app).splitlines()
        for name in ("宽名字", "n a me"):
            assert any(name in row and "description" in row for row in rows)
        popup.show_arguments(TuiCommand("@file", "Files", ""), arguments[2:])
        await pilot.pause()
        [row] = [line for line in screen_text(app).splitlines() if "long" in line]
        assert row.rstrip().endswith("…")


async def test_suggestion_snapshot_tracks_query_replacement_aliases_and_dismissal():
    command = TuiCommand(
        "/control",
        "Control",
        "",
        "[start|stop]",
        aliases=("/CTL",),
        argument_options=(TuiCommandArgument("start", ""), TuiCommandArgument("stop", "")),
    )
    app = PopupApp()
    async with app.run_test():
        popup = app.query_one(CommandPopup)
        popup.show_arguments(command, command.argument_options, query="st")
        assert popup.choices.suggestion_for("/control st") == "art"
        popup.navigate(1)
        assert popup.choices.suggestion_for("/ctl st") == "op"
        assert popup.choices.suggestion_for("/control s") is None
        assert popup.choices.suggestion_for("/other st") is None
        popup.show_arguments(command, (command.argument_options[0],), query="sta")
        assert popup.choices.suggestion_for("/control st") is None
        assert popup.choices.suggestion_for("/control sta") == "rt"
        popup.hide()
        assert popup.choices.suggestion_for("/control sta") is None

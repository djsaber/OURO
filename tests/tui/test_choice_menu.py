from dataclasses import replace

from textual.app import App
from textual.widgets import OptionList

from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from tests.tui.helpers import resize_terminal


class ChoiceApp(App):
    CSS = """
    #choice-panel {width: 72; height: auto; max-height: 27;}
    #choice-title {height: 2;}
    #choice-filter {height: 3;}
    #choice-list {height: auto; max-height: 20;}
    #choice-hint {height: 2;}
    """


async def test_large_menu_filters_and_selects_an_entry_after_resize():
    choices = tuple(
        Choice(str(index), f"Entry {index}", trailing="Ready", group=f"Group {index // 100}")
        for index in range(1000)
    )
    app = ChoiceApp()
    async with app.run_test(size=(100, 32)) as pilot:
        menu = ChoiceScreen(title="Entries", placeholder="Filter…", choices=choices)
        selected = []
        await app.push_screen(menu, selected.append)
        await pilot.pause()
        menu.update_choices((*choices[:-1], replace(choices[-1], trailing="Changed")))
        await resize_terminal(pilot, 40, 16)
        await pilot.press("9", "9", "9", "enter")
        assert selected == ["999"]


async def test_group_status_refresh_preserves_scrolled_selection():
    choices = tuple(
        Choice(str(i), f"Entry {i}", group="Jobs", group_trailing="Busy") for i in range(60)
    )
    app = ChoiceApp()
    async with app.run_test(size=(70, 20)) as pilot:
        menu = ChoiceScreen(title="Jobs", placeholder="Filter", choices=choices)
        selected = []
        await app.push_screen(menu, selected.append)
        await pilot.pause()
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("48")
        await pilot.pause()
        options.highlighted = options.get_option_index("45")
        await pilot.pause()
        top = options.scroll_y
        assert top > 0
        menu.update_choices(tuple(replace(c, group_trailing="Done") for c in choices))
        await pilot.pause()
        options = menu.query_one(OptionList)
        assert options.scroll_y == top
        assert options.highlighted == options.get_option_index("45")
        await pilot.press("enter")
        assert selected == ["45"]

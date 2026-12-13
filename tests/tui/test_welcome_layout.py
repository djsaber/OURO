from ouro_tui_themes.packs import PACKAGES
from textual import events

from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.welcome import welcome_catalog
from tests.tui.helpers import (
    resize_terminal,
    run_ready_app,
    wait_for_worker_group,
    wait_until,
)

WELCOME_STYLES = welcome_catalog(PACKAGES)


async def test_welcome_file_picker_filters_and_attaches_after_terminal_shrinks(
    window_client, tmp_path
):
    target = tmp_path / "notes.txt"
    target.write_text("meeting notes", encoding="utf-8")
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    async with run_ready_app(app, size=(100, 33)) as pilot:
        app.state.status.workspace = str(tmp_path)
        composer = app.query_one(Composer)
        await pilot.press("@", *"file", "enter")
        await wait_for_worker_group(app, pilot, group="attachment-directory")
        await resize_terminal(pilot, 40, 16)
        await pilot.press(*"notes")
        popup = app.query_one(CommandPopup)
        assert popup.display and popup.region in app.screen.region
        assert not popup.region.overlaps(composer.region)
        assert popup.selected_argument.value == str(target)
        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="attachment-reference")
        assert [ref.path for ref in composer.input_content.attachments] == [str(target)]
        assert app.focused is composer and not popup.display


async def test_animation_keeps_editor_layout_and_cursor_stable_during_cjk_edits(
    window_client, tmp_path
):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    async with run_ready_app(app, size=(140, 50)) as pilot:
        welcome = app.query_one(WelcomePanel)
        await welcome.set_welcome_style(WELCOME_STYLES["quantum-veil"])
        await pilot.pause()
        matrix = welcome.page.matrix
        composer = app.query_one(Composer)
        before = composer.region
        elapsed = matrix.elapsed
        expected = ""
        for key in ("你", "好", "世", "界", "backspace", "backspace", "backspace", "backspace"):
            deleting = key == "backspace"
            expected = expected[:-1] if deleting else expected + key
            app.post_message(events.Key(key, None if deleting else key))
            await wait_until(
                lambda text=expected: composer.text == text, pilot, description="CJK edit applied"
            )
            assert composer.region == before
            assert app.cursor_position == composer.cursor_screen_offset
            assert app.focused is composer
        assert composer.text == ""
        await wait_until(
            lambda: matrix.elapsed > elapsed, pilot, description="animation frame during editing"
        )
        assert matrix.elapsed > elapsed
        assert composer.region == before
        assert app.cursor_position == composer.cursor_screen_offset

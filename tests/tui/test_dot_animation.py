import threading

import pytest
from ouro_tui_themes.packs import PACKAGES
from ouro_tui_themes.tools.dot_matrix.raster import DotArtwork, PhosphorRaster
from ouro_tui_themes.tools.dot_matrix.widget import DotMatrix
from textual.app import App
from textual.widgets import TextArea
from textual.worker import WorkerFailed

from ouro.tui.workspace.welcome import welcome_catalog
from tests.tui.helpers import wait_until

WELCOME_STYLES = welcome_catalog(PACKAGES)


class ArtworkApp(App):
    CSS = "DotMatrix {width: 38; height: 8;} TextArea {height: 4;}"

    def compose(self):
        yield DotMatrix(WELCOME_STYLES["event-horizon"].create().artwork)
        yield TextArea()


async def test_frame_computation_does_not_block_editing_or_publish_obsolete_size(monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = PhosphorRaster.frame

    def slow_frame(raster, *args, **kwargs):
        started.set()
        assert release.wait(10)
        return original(raster, *args, **kwargs)

    app = ArtworkApp()
    async with app.run_test() as pilot:
        matrix = app.query_one(DotMatrix)
        editor = app.query_one(TextArea)
        editor.focus()
        monkeypatch.setattr(PhosphorRaster, "frame", slow_frame)
        try:
            matrix.set_active(True)
            await wait_until(started.is_set, pilot, description="off-loop frame computation")
            await pilot.press("a", "b", "backspace", "c")
            assert editor.text == "ac"
            assert app.focused is editor
            assert app.cursor_position == editor.cursor_screen_offset
            matrix.styles.width = 30
            await pilot.pause()
            matrix.styles.width = 32
            await pilot.pause()
        finally:
            release.set()
        matrix.set_active(False)
        await wait_until(
            lambda: matrix.size.width == 32 and matrix.render_line(0).cell_length == 32,
            pilot,
            description="frame for the latest viewport",
        )
        assert all(matrix.render_line(y).cell_length == 32 for y in range(matrix.size.height))


async def test_numerical_failure_is_reported_by_the_owned_worker():
    def broken(grid):
        raise RuntimeError("particle preparation failed")

    class BrokenApp(App):
        def compose(self):
            yield DotMatrix(DotArtwork(broken, span=(4.0, 2.0)))

    with pytest.raises(WorkerFailed, match="particle preparation failed"):
        async with BrokenApp().run_test() as pilot:
            await pilot.pause()

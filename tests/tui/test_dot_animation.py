import asyncio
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
    event_loop_thread = threading.get_ident()

    def slow_frame(raster, *args, **kwargs):
        assert threading.get_ident() != event_loop_thread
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
            lambda: matrix._raster is not None and matrix._raster.columns == 32,
            pilot,
            description="frame for the latest viewport",
        )
        assert matrix._raster is not None and matrix._raster.columns == 32
        assert all(line.cell_length == 32 for line in matrix._lines)


@pytest.mark.parametrize("unmount", [False, True])
async def test_inflight_frame_cannot_publish_after_pause_or_unmount(monkeypatch, unmount):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = PhosphorRaster.frame
    event_loop_thread = threading.get_ident()

    def slow_frame(raster, *args, **kwargs):
        assert threading.get_ident() != event_loop_thread
        started.set()
        try:
            assert release.wait(10)
            return original(raster, *args, **kwargs)
        finally:
            finished.set()

    app = ArtworkApp()
    async with app.run_test() as pilot:
        matrix = app.query_one(DotMatrix)
        async with asyncio.timeout(2):
            while matrix._raster is None or matrix._rendering or matrix._pending_frame:
                await asyncio.sleep(0.01)
        before = matrix._lines
        monkeypatch.setattr(PhosphorRaster, "frame", slow_frame)
        matrix.set_active(True)
        try:
            await wait_until(started.is_set, pilot, description="held frame before teardown")
            if unmount:
                await asyncio.wait_for(matrix.remove(), 1)
                assert not any(worker.node is matrix for worker in app.workers)
            else:
                matrix.set_active(False)
                assert matrix._lines == before
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 1)
        await pilot.pause()
        assert matrix._lines == () if unmount else matrix._lines == before


async def test_numerical_failure_is_reported_by_the_owned_worker():
    def broken(grid):
        raise RuntimeError("particle preparation failed")

    class BrokenApp(App):
        def compose(self):
            yield DotMatrix(DotArtwork(broken, span=(4.0, 2.0)))

    with pytest.raises(WorkerFailed, match="particle preparation failed"):
        async with BrokenApp().run_test() as pilot:
            await pilot.pause()

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import SessionListQuery
from ouro.serialization.input import InputContent
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.drafts import TuiInputDraftStore
from ouro.tui.workspace.composer.input import Composer
from tests.tui.helpers import (
    run_ready_app,
)


async def test_restored_upload_delete_undo_and_discard_do_not_create_session(
    window_client, tmp_path
):
    source = tmp_path / "upload.txt"
    source.write_text("keep source")
    root = tmp_path / "home"
    app = OuroTuiApp(client=await window_client(root, configured=True))
    async with run_ready_app(app):
        await app.workspace.inputs.attach_files((source,))
        identity = app.workspace.inputs.drafts.welcome_resource_id
    restarted = OuroTuiApp(client=await window_client(root))
    async with run_ready_app(restarted) as pilot:
        composer = restarted.query_one(Composer)
        original = composer.input_content
        composer.move_cursor((0, 0))
        await pilot.press("delete")
        assert composer.input_content == InputContent()
        composer.undo()
        assert composer.input_content == original
        composer.redo()
        await pilot.pause()
        with SQLiteStore(root) as store:
            assert store.query.list_sessions(SessionListQuery()) == []
    assert not (root / "resources" / identity).exists()
    assert TuiInputDraftStore(root).load().welcome.is_empty
    assert source.read_text() == "keep source"

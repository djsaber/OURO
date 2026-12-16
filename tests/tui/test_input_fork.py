import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.client import HostClient
from ouro.tui.workspace.composer.input import Composer
from tests.tui.helpers import run_conversation, run_ready_app, wait_until


async def test_restore_only_selected_attachments_in_input_order(window_client, tmp_path):
    client = await window_client(tmp_path)
    sid = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
    url = f"/v1/sessions/{sid}/resources"
    ids = []
    for name in ("unused.txt", "one.txt", "two.txt"):
        path = tmp_path / name
        path.write_text(name)
        ref = await client.request("POST", url + "/import", path=str(path))
        ids.append(ref["resource_id"])
    (tmp_path / "resources" / sid / ids[0]).unlink()
    host = HostClient(lambda _: None, client=client)
    selected = await host.sessions.input_attachments(sid, (ids[2], ids[1], ids[2]))
    assert [file.name for file in selected] == ["two.txt", "one.txt", "two.txt"]


@pytest.mark.parametrize("text", ["Review the evidence", ""])
async def test_fork_and_edit_restore_complete_input_without_reupload(
    window_client, tmp_path, text, monkeypatch
):
    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "First input")
    source = tmp_path / "evidence.txt"
    source.write_text("Uploaded evidence.", encoding="utf-8")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_text(text)
        await app.workspace.inputs.attach_files((source,))
        original = composer.input_content
        [rid] = original.resource_refs
        await pilot.press("enter")
        await wait_until(
            lambda: (
                len(app.workspace.completion.fork_arguments()) == 3
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="second input committed",
        )
        assert [item.value for item in app.workspace.completion.fork_arguments()] == [
            "full",
            "#1",
            "#2",
        ]

        def no_import(*args, **kwargs):
            pytest.fail("Restoring an existing input must use its session files")

        monkeypatch.setattr(app.client.sessions, "import_attachments", no_import)
        source.unlink()
        await app.workspace.commands.fork_session("#2")
        await wait_until(
            lambda: app.client.selection.session_id != root, pilot, description="fork selected"
        )
        branch = app.client.selection.session_id
        assert branch and branch != root
        assert composer.input_content == original
        branch_file = tmp_path / "resources" / branch / rid
        assert branch_file.read_text() == "Uploaded evidence."
        branch_file.write_text("Branch edits.")
        assert (tmp_path / "resources" / root / rid).read_text() == "Uploaded evidence."
        await pilot.press("enter")
        await wait_until(
            lambda: (
                len(app.workspace.completion.fork_arguments()) == 3
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="branch submission",
        )
        with SQLiteStore(tmp_path) as store:
            assert len(store.resources.list(branch)) == 1
            assert len(store.resources.list(root)) == 1
        await app.workspace.commands.dispatch_command("/edit #2")
        await wait_until(
            lambda: "Edit Message" in composer.text, pilot, description="branch input editing"
        )
        assert composer.input_content == original

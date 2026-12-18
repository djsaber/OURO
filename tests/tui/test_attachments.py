import asyncio
import re
import sys
from contextlib import contextmanager
from functools import partial
from threading import Event

import pytest
from textual import events
from textual.app import App
from textual.worker import WorkerCancelled

import ouro.tui.workspace.composer.attachment_paths as attachment_paths
from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import QueuedInput, SessionListQuery
from ouro.serialization.input import InputAttachment, InputContent
from ouro.tui.app import OuroTuiApp
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.workspace.composer.attachment_paths import pasted_files
from ouro.tui.workspace.composer.attachment_picker import AttachmentPicker
from ouro.tui.workspace.composer.drafts import TuiInputDraftStore
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from tests.tui.helpers import (
    attachment_history,
    command_popup_text,
    run_ready_app,
    seed_history,
    wait_for_events,
    wait_for_worker_group,
    wait_for_workers,
)


@pytest.mark.parametrize("prompt", ("Explain this file", ""))
async def test_attachment_input_appears_once_in_conversation(prompt, tmp_path):
    item = InputAttachment(resource_id="r", name="SECURITY.md")
    messages = await attachment_history(tmp_path, prompt, item.name)
    entries = project_transcript_entries(
        tuple(messages),
        (),
        (),
        mutable_tool_call_keys=frozenset(),
    )
    user_entries = [entry for entry in entries if entry.kind == "user"]
    assert len(user_entries) == 1
    assert user_entries[0].text.count(item.name) == 1
    if prompt:
        assert user_entries[0].text.count(prompt) == 1


def test_batch_path_paste_is_conservative(tmp_path):
    one, two = tmp_path / "测试 文件.txt", tmp_path / "two.txt"
    one.write_text("one", encoding="utf-8")
    two.write_text("two", encoding="utf-8")
    assert pasted_files(f'"{one}" "{two}"') == (one, two)
    assert pasted_files(f"'{one}'\n'{two}'") == (one, two)
    assert pasted_files(one.as_uri()) == (one,)
    assert pasted_files(str(one)) == (one,)
    for value in (
        f"look at {one}",
        f'"{one}" --flag',
        f'"{one}',
        str(tmp_path),
        "a@b.com",
        "$(command)",
    ):
        assert pasted_files(value) == ()


def test_pasted_local_file_uris_decode_escaped_names_once(tmp_path):
    first = tmp_path / "资料 #100%20.txt"
    second = tmp_path / "two.txt"
    first.touch()
    second.touch()
    local = first.as_uri().replace("file://", "file://localhost", 1)
    assert pasted_files(f'"{local}"\n{second.as_uri()}') == (first, second)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive letters")
def test_pasted_file_uri_accepts_escaped_windows_drive(tmp_path):
    path = tmp_path / "literal%3A.txt"
    path.touch()
    letter = path.drive[0]
    escaped = f"%{ord(letter):02X}"
    for drive in (letter + "%3A", letter + "%3a", escaped + ":", escaped + "%3A"):
        uri = path.as_uri().replace(path.drive, drive)
        assert pasted_files(uri) == (path,)
    assert pasted_files(path.as_uri().replace(path.drive, letter + "|")) == ()


def test_bad_file_uri_keeps_the_whole_paste_as_text(tmp_path):
    path = tmp_path / "one.txt"
    path.touch()
    uri = path.as_uri()
    for invalid in (
        "file://[invalid/file.txt",
        "file:relative.txt",
        uri.replace("file://", "file://remote.invalid", 1),
        uri + "?download=1",
        uri + "#section",
    ):
        assert pasted_files(invalid) == ()
        assert pasted_files(f"{uri}\n{invalid}") == ()


def test_picker_filters_entries_and_marks_only_selected_files(tmp_path):
    (tmp_path / "child").mkdir()
    path = tmp_path / "notes.txt"
    path.write_text("notes")
    picker = AttachmentPicker(tmp_path)
    picker.entries = picker.read_directory(tmp_path)
    picker.toggle(str(path))
    arguments = picker.arguments("", DEFAULT_TUI_THEME)
    assert [item.display_label for item in arguments] == [
        "..",
        "child",
        "notes.txt",
    ]
    assert [item.checked for item in arguments] == [None, None, True]
    assert picker.arguments("missing", DEFAULT_TUI_THEME) == ()
    picker.toggle(str(path))
    assert picker.arguments("notes", DEFAULT_TUI_THEME)[0].checked is False


async def test_directory_navigation_keeps_visible_listing_until_read_completes(
    window_client, tmp_path, monkeypatch
):
    child = tmp_path / "child"
    child.mkdir()
    for index in range(6):
        (tmp_path / f"file-{index}.txt").write_text("parent")
        (child / f"nested-{index}.txt").write_text("child")
    app = OuroTuiApp(client=await window_client(tmp_path / "home", configured=True))
    async with run_ready_app(app) as pilot:
        app.state.status.workspace = str(tmp_path)
        composer = app.query_one(Composer)
        await pilot.press("@", *"file")
        popup = app.query_one(CommandPopup)
        read_directory = AttachmentPicker.read_directory
        loop = asyncio.get_running_loop()
        for index, destination in enumerate((tmp_path, child, tmp_path)):
            entered, release = asyncio.Event(), Event()

            def delayed_read(directory, started=entered, finished=release):
                loop.call_soon_threadsafe(started.set)
                finished.wait()
                return read_directory(directory)

            monkeypatch.setattr(AttachmentPicker, "read_directory", staticmethod(delayed_read))
            previous_label = ("@file", "file-3.txt", "nested-3.txt")[index]
            try:
                if index == 0:
                    await pilot.press("enter")
                else:
                    app.window.start(
                        partial(app.workspace.completion.load_attachment_directory, destination),
                        group="attachment-directory",
                        exclusive=True,
                    )
                await wait_for_events(
                    entered, pilot=pilot, description="directory read before listing replacement"
                )
                await pilot.pause()
                assert popup.display and previous_label in command_popup_text(popup).plain
                if index < 2:
                    query = "file-3" if index == 0 else "nested-3"
                    composer.set_attachment_query(query)
                    await pilot.press("down", "enter", "space")
                    await pilot.pause()
                    assert composer.text == f"@file {query}"
                    assert previous_label in command_popup_text(popup).plain
            finally:
                release.set()
                await wait_for_worker_group(app, pilot, group="attachment-directory")
            await app.screen.wait_for_refresh()
            picker = app.window.attachment_picker
            assert picker.directory == destination and popup._heading == str(destination)
            assert composer.text == ("@file file-3", "@file nested-3", "@file ")[index]
            assert popup.region.bottom <= composer.region.y
            assert popup._spinner_timer is None
            assert popup.display and not picker.loading
            values = {argument.value for argument in popup._arguments}
            if index < 2:
                expected = destination / ("file-3.txt" if index == 0 else "nested-3.txt")
                assert values == {str(expected)}
            else:
                assert {str(tmp_path / f"file-{number}.txt") for number in range(6)} <= values


async def test_unreadable_directory_retains_listing_filter_and_selection(
    window_client, tmp_path, monkeypatch
):
    child = tmp_path / "child"
    child.mkdir()
    path = tmp_path / "notes.txt"
    path.write_text("notes")
    app = OuroTuiApp(client=await window_client(tmp_path / "home", configured=True))
    async with run_ready_app(app) as pilot:
        app.state.status.workspace = str(tmp_path)
        await pilot.press("@", *"file", "enter")
        await wait_for_workers(app, [w for w in app.workers if w.group == "attachment-directory"])
        picker = app.window.attachment_picker
        picker.toggle(str(path))
        composer = app.query_one(Composer)
        composer.set_attachment_query("child")
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        visible = command_popup_text(popup)
        errors = []

        def unreadable(_directory):
            raise PermissionError("Directory access denied")

        monkeypatch.setattr(picker, "read_directory", unreadable)
        monkeypatch.setattr(app, "notify", lambda message, **_kwargs: errors.append(message))
        await app.workspace.completion.load_attachment_directory(child)
        await pilot.pause()
        assert errors == ["Directory access denied"]
        assert command_popup_text(popup) == visible and composer.text == "@file child"
        assert picker.directory == tmp_path and picker.selected == [path]
        assert not picker.loading


async def test_picker_retains_multiselection_across_directories_and_confirms_directly(
    window_client, tmp_path
):
    child = tmp_path / "child"
    child.mkdir()
    one, two = tmp_path / "one.txt", child / "two.txt"
    one.write_text("one")
    two.write_text("two")
    app = OuroTuiApp(client=await window_client(tmp_path / "home", configured=True))
    async with run_ready_app(app) as pilot:
        app.state.status.workspace = str(tmp_path)
        screen = app.screen
        composer = app.query_one(Composer)
        await pilot.press("@", *"file", "enter")
        await wait_for_workers(app, [w for w in app.workers if w.group == "attachment-directory"])
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        assert app.screen is screen and app.focused is composer
        assert popup.display and popup.region.bottom <= composer.region.y
        folder = next(item for item in popup._arguments if item.value == str(child))
        assert folder.display_label == "child"
        rows = command_popup_text(popup).plain.splitlines()
        assert app.tui_theme.unselected_choice_marker in next(
            row for row in rows if "one.txt" in row
        )
        for marker in (
            app.tui_theme.selected_choice_marker,
            app.tui_theme.unselected_choice_marker,
        ):
            for name in ("..", "child"):
                assert marker not in next(row for row in rows if name in row)
        composer.set_attachment_query("one.txt")
        await pilot.pause()
        await pilot.press("space")
        picker = app.window.attachment_picker
        assert picker.selected == [one]
        rows = command_popup_text(popup).plain.splitlines()
        assert app.tui_theme.selected_choice_marker in next(row for row in rows if "one.txt" in row)
        composer.set_attachment_query("child")
        await pilot.pause()
        await pilot.press("space")
        assert picker.selected == [one]
        await pilot.press("enter")
        await wait_for_workers(app, [w for w in app.workers if w.group == "attachment-directory"])
        assert picker.directory == child
        composer.set_attachment_query("two.txt")
        await pilot.pause()
        await pilot.press("space")
        assert picker.selected == [one, two]
        composer.set_attachment_query("")
        await pilot.pause()
        await pilot.press("up", "enter")
        await wait_for_workers(app, [w for w in app.workers if w.group == "attachment-directory"])
        assert picker.directory == tmp_path and picker.selected == [one, two]
        composer.set_attachment_query("one.txt")
        await pilot.pause()
        await pilot.press("enter")
        await wait_for_workers(
            app,
            [w for w in app.workers if w.group in {"attachment-import", "attachment-reference"}],
        )
        await pilot.pause()
        assert [item.name for item in composer.input_content.attachments] == [one.name, two.name]
        assert not composer.attachment_menu_open and not popup.display
        assert app.screen is screen


async def test_import_queue_cancel_and_draft_restart_restore_exact_input(window_client, tmp_path):
    sid = seed_history(tmp_path, "queued attachments", ())
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True), resume_session_id=sid)
    one, two = tmp_path / "sample file.txt", tmp_path / "two.bin"
    one.write_text("data", encoding="utf-8")
    two.write_bytes(b"\x00\xff")
    async with run_ready_app(app, size=(100, 32)) as pilot:
        composer = app.query_one(Composer)
        composer.load_text("before after")
        composer.move_cursor((0, 7))
        await app.workspace.inputs.attach_files(f'"{one}" "{two}"')
        await pilot.pause()
        content = composer.input_content
        assert content.text == "before after"
        assert [item.name for item in content.attachments] == [one.name, two.name]
        assert [item.text_offset for item in content.attachments] == [7, 7]
        session_id = app.client.selection.session_id
        with SQLiteStore(tmp_path) as store:
            assert not store.query.list_messages(sid).messages
            queued = store.ledger.enqueue_input(
                sid,
                QueuedInput(
                    {
                        "text": content.text,
                        "attachments": [a.model_dump(mode="json") for a in content.attachments],
                        "resource_ids": list(content.resource_refs),
                    }
                ),
            )
        composer.load_text("new draft")
        await app.workspace.inputs.sync_queued_inputs()
        panel = app.query_one(QueuedInputPanel)
        assert panel.inputs[0].payload["attachments"] == [
            a.model_dump(mode="json") for a in content.attachments
        ]
        assert (
            app.workspace.completion.queued_input_arguments()[0].trailing_badge == "2 attachments"
        )
        await app.workspace.commands.unqueue_message(queued.input_id)
        restored = composer.input_content
        assert restored.text == "new draft\nbefore after"
        assert [item.text_offset for item in restored.attachments] == [17, 17]
        with SQLiteStore(tmp_path) as store:
            assert not store.query.list_queued_inputs(sid)
        await pilot.pause()
    restarted = OuroTuiApp(
        client=await window_client(tmp_path, configured=True), resume_session_id=session_id
    )
    async with run_ready_app(restarted):
        assert restarted.query_one(Composer).input_content == restored


@pytest.mark.parametrize("key, mode", (("enter", "follow_up"), ("ctrl+g", "steer")))
async def test_composer_at_and_plain_paste_do_not_confuse_attachment_identity(
    window_client, tmp_path, monkeypatch, key, mode
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    submitted = []
    monkeypatch.setattr(
        app.workspace.inputs,
        "submit_run",
        lambda content, mode, *, context: submitted.append(
            (content.text, mode, content.attachments)
        ),
    )
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_text("name")
        composer.move_cursor((0, 4))
        await pilot.press("@")
        assert composer.input_content == InputContent(text="name@")
        composer.load_text("check ")
        composer.move_cursor((0, 0))
        await pilot.press("@", *"file", "enter")
        await pilot.pause()
        assert composer.attachment_menu_open and app.query_one(CommandPopup).display
        await pilot.press("escape")
        await pilot.pause()
        assert composer.input_content == InputContent(text="check ")
        composer.move_cursor((0, 6))
        await app.workspace.inputs.attach_files("/ordinary text to paste")
        assert composer.input_content.text == "check /ordinary text to paste"

        attachment = InputAttachment(resource_id="r", name="file.txt", text_offset=7)
        for content, position, expected in (
            (InputContent(), 0, "@file missing text"),
            (
                InputContent(text="before after", attachments=(attachment,)),
                0,
                "@file missing textbefore after",
            ),
        ):
            composer.load_input(content)
            composer.move_cursor((0, position))
            await pilot.press("@", *"file", "enter")
            await wait_for_workers(
                app, [w for w in app.workers if w.group == "attachment-directory"]
            )
            await pilot.press(*"missing text")
            await pilot.pause()
            assert app.query_one(CommandPopup).display
            assert app.query_one(CommandPopup).selected_argument is None
            await pilot.press(key)
            await pilot.pause()
            text, submitted_mode, attachments = submitted[-1]
            assert (text, submitted_mode) == (expected, mode)
            assert attachments == tuple(
                item.model_copy(
                    update={"text_offset": item.text_offset + len("@file missing text")}
                )
                for item in content.attachments
            )
            assert composer.input_content.is_empty
            assert not composer.attachment_menu_open and app.window.attachment_picker is None


async def test_transient_commands_preserve_attachment_spans():
    app = App()
    composer = Composer()
    async with app.run_test():
        await app.mount(composer)
        content = InputContent(
            text="draft",
            attachments=(InputAttachment(resource_id="r", name="file.txt", text_offset=5),),
        )
        composer.load_input(content)
        composer.load_command("/model ", draft=composer.input_text)
        assert composer.draft_content == content
        composer.restore_command_draft(composer.command_context()[1])
        assert composer.input_content == content


async def test_unsupported_draft_file_is_not_overwritten_by_new_input(window_client, tmp_path):
    path = tmp_path / "config" / "tui-input-drafts.json"
    path.parent.mkdir(parents=True)
    original = b'{"welcome":"old draft","sessions":[]}'
    path.write_bytes(original)
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        assert app.workspace.inputs.error is not None
        app.query_one(Composer).load_text("new draft")
        await pilot.pause()
    assert path.read_bytes() == original


@pytest.mark.parametrize("existing", (False, True))
@pytest.mark.parametrize("source", ("terminal", "terminal-after-blur", "clipboard"))
async def test_long_text_paste_uploads_and_restores_on_both_pages(
    window_client, tmp_path, existing, source
):
    root = tmp_path / "home"
    origin = seed_history(root, "Paste", ()) if existing else None
    app = OuroTuiApp(client=await window_client(root, configured=True), resume_session_id=origin)
    text = "  中文😀\r\n\t" * 600 + " trailing \n"
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_text("before after")
        composer.move_cursor((0, 7))
        if source == "terminal-after-blur":
            app.post_message(events.AppBlur())
            await pilot.pause()
            assert not app.app_focus and app.focused is None
        if source.startswith("terminal"):
            app.post_message(events.Paste(text))
        else:
            composer._clipboard_reader = lambda: text
            await composer._paste_system_clipboard().wait()
        await pilot.pause()
        await wait_for_workers(app, [w for w in app.workers if w.group == "attachment-import"])
        content = composer.input_content
        assert content.text == "before after"
        assert len(content.attachments) == 1
        assert app.app_focus and app.focused is composer
        attachment = content.attachments[0]
        assert attachment.kind == "upload" and attachment.text_offset == 7
        assert re.fullmatch(r"pasted-text_[0-9a-f]{32}\.txt", attachment.name)
        identity = origin or app.workspace.inputs.drafts.welcome_resource_id
        file = root / "resources" / identity / attachment.resource_id / attachment.name
        assert file.read_bytes() == text.encode("utf-8")
        assert app.client.selection.session_id == origin
        with SQLiteStore(root) as store:
            assert len(store.query.list_sessions(SessionListQuery())) == int(existing)
        assert TuiInputDraftStore(root).load().content_for(origin) == content
        composer.undo()
        assert composer.input_content == InputContent(text="before after")
        composer.redo()
        assert composer.input_content == content
        await pilot.pause()
    restarted = OuroTuiApp(
        client=await window_client(root, configured=True), resume_session_id=origin
    )
    async with run_ready_app(restarted):
        assert restarted.query_one(Composer).input_content == content
        assert file.read_bytes() == text.encode("utf-8")


async def test_only_the_current_paste_length_triggers_text_attachment(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_text("x" * 3999)
        composer.move_cursor(composer.document.end)
        await pilot.press("y", "z")
        assert composer.input_content == InputContent(text="x" * 3999 + "yz")
        text = "文" * 4000
        for _ in range(2):
            app.post_message(events.Paste(text))
            await pilot.pause()
        assert composer.input_content == InputContent(text="x" * 3999 + "yz" + text * 2)
        assert app.workspace.inputs.drafts.welcome_resource_id is None


async def test_each_long_paste_uses_an_independent_named_attachment(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        text = "x" * 4001
        for _ in range(2):
            app.post_message(events.Paste(text))
            await pilot.pause()
            await wait_for_workers(app, [w for w in app.workers if w.group == "attachment-import"])
        items = app.query_one(Composer).input_content.attachments
        assert len(items) == 2
        assert items[0].name != items[1].name
        assert items[0].resource_id != items[1].resource_id


@pytest.mark.parametrize("outcome", ("cancel", "failure"))
async def test_long_paste_cleanup_always_releases_input(
    window_client, tmp_path, monkeypatch, outcome
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    reached, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    source_file = attachment_paths.pasted_text_file
    sources, errors = [], []

    @contextmanager
    def delayed_cleanup(text):
        with source_file(text) as path:
            sources.append(path)
            yield path
            loop.call_soon_threadsafe(reached.set)
            assert release.wait(10)
            if outcome == "failure":
                raise OSError("Temporary source cleanup failed")

    monkeypatch.setattr("ouro.tui.workspace.input_flow.pasted_text_file", delayed_cleanup)
    async with run_ready_app(app) as pilot:
        monkeypatch.setattr(app, "notify", lambda message, **_kwargs: errors.append(message))
        composer = app.query_one(Composer)
        worker = app.window.start(
            partial(app.workspace.inputs.attach_files, "x" * 4001), group="attachment-import"
        )
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            if outcome == "cancel":
                worker.cancel()
            await pilot.pause()
            assert composer.import_pending
        finally:
            release.set()
        if outcome == "cancel":
            with pytest.raises(WorkerCancelled):
                await worker.wait()
        else:
            await worker.wait()
            assert errors == ["Temporary source cleanup failed"]
        assert not sources[0].exists()
        assert not composer.import_pending and composer.has_focus
        assert len(composer.input_content.attachments) == 1
        await pilot.press("x")
        assert composer.input_content.text == "x"

import pytest
from textual import events
from textual.widgets import Static

from ouro.serialization.input import InputContent, InputFileReference, InputSkillReference
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.attachment_picker import AttachmentEntry, AttachmentPicker
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from tests.tui.helpers import (
    resize_terminal,
    run_ready_app,
    screen_text,
    wait_for_workers,
    wait_until,
)


async def test_large_file_menu_drains_arrow_bursts_then_filters_and_selects(
    window_client, tmp_path, monkeypatch
):
    entries = tuple(
        AttachmentEntry(tmp_path / f"file-{index:05}.txt", False) for index in range(10000)
    )
    monkeypatch.setattr(AttachmentPicker, "read_directory", staticmethod(lambda _: entries))
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(60, 26)) as pilot:
        app.state.session.workspace = str(tmp_path)
        composer = app.query_one(Composer)
        await pilot.press("@", *"file", "enter")
        await wait_for_workers(
            app, [worker for worker in app.workers if worker.group == "reference-options"]
        )
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        for key in ["down"] * 120 + ["up"] * 40:
            app.post_message(events.Key(key, None))
        await pilot.pause()
        assert popup.choices.selected_argument.value == str(entries[79].path)
        assert entries[79].path.name in screen_text(app)
        assert app.focused is composer and composer.text == "@file "
        await pilot.press("space")
        assert app.window.reference_picker.selected == [entries[79].path]
        composer.set_attachment_query("file-00079")
        await wait_until(
            lambda: popup.scroll_y == 0 and entries[79].path.name in screen_text(app),
            pilot,
            description="filtered file visible after the menu scrolls back",
        )
        assert popup.choices.selected_argument.checked
        visible = screen_text(app)
        assert entries[79].path.name in visible
        assert entries[78].path.name not in visible and entries[80].path.name not in visible
        await pilot.press("escape")
        assert not popup.display and composer.input_content.is_empty


@pytest.mark.parametrize("kind", ("file", "skill"))
async def test_reference_heading_and_count_stay_visible_while_scrolling_and_filtering(
    window_client, tmp_path, kind
):
    for index in range(20):
        name = f"item-{index:02}"
        (tmp_path / f"{name}.txt").write_text(name, encoding="utf-8")
        skill = tmp_path / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: Test skill.\n---\nTest instructions.")
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(44, 22)) as pilot:
        app.state.session.workspace = str(tmp_path)
        composer = app.query_one(Composer)
        await pilot.press("@", *kind, "enter")
        popup = app.query_one(CommandPopup)
        heading = popup.query_one("#command-popup-heading", Static)
        await wait_until(lambda: heading.display, pilot, description=f"@{kind} menu ready")
        composer.set_attachment_query("item")
        await pilot.pause()
        assert heading.display and heading.content.plain.endswith("[0]")
        assert heading.region.y == popup.content_region.y
        initial_y = heading.region.y
        await pilot.press("space", *(["down"] * 19))
        await pilot.pause()
        assert heading.region.y == initial_y
        assert heading.content.plain.endswith("[1]")
        assert "item-19" in screen_text(app)
        await pilot.press("down", "space")
        assert heading.content.plain.endswith("[0]")
        await pilot.press("space")
        await resize_terminal(pilot, 60, 26)
        await pilot.pause()
        assert heading.content.plain.endswith("[1]")
        composer.set_attachment_query("unmatched")
        await pilot.pause()
        assert popup.display and heading.display and heading.content.plain.endswith("[1]")
        assert popup.choices.selected_argument is None
        assert composer.draft_content.is_empty
        await pilot.press("enter")
        await wait_for_workers(
            app, [worker for worker in app.workers if worker.group == "attachment-reference"]
        )
        content = composer.input_content
        assert len(content.elements) == 1 and content.text == ""
        assert composer.text == ("@item-00.txt " if kind == "file" else "@item-00 ")
        assert not popup.display


@pytest.mark.parametrize("kind", ("file", "skill"))
async def test_reference_commands_only_open_at_the_start_of_the_input(
    window_client, tmp_path, kind
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        for text, cursor in (
            ("name", (0, 4)),
            (" ", (0, 1)),
            ("check ", (0, 6)),
            ("check\n", (1, 0)),
        ):
            composer.load_text(text)
            composer.move_cursor(cursor)
            await pilot.press("@", *kind, "space")
            assert composer.input_content == InputContent(text=text + f"@{kind} ")
            assert not composer.attachment_menu_open and not popup.display
        for element in (
            InputFileReference(name="notes.txt", path=str(tmp_path / "notes.txt")),
            InputSkillReference(name="reviewer"),
        ):
            original = InputContent.from_elements("", (element,))
            composer.load_input(original)
            composer.move_cursor((0, len(composer.text)))
            await pilot.press("@", *kind, "space")
            assert composer.input_content.text == f"@{kind} "
            assert composer.input_content.elements == original.elements
            assert not composer.attachment_menu_open and not popup.display
            composer.load_input(original)
            composer.move_cursor((0, 0))
            await pilot.press("@", *kind, "enter")
            await pilot.pause()
            assert composer.attachment_menu_open and popup.display
            assert composer.draft_content == original
            await pilot.press("escape")
            assert composer.input_content == original


async def test_stale_session_picker_failure_is_silent(window_client, tmp_path, monkeypatch):
    from tests.tui.helpers import run_conversation, wait_for_worker_group

    client = await window_client(tmp_path, configured=True)
    sid = await run_conversation(client, "question")
    app = OuroTuiApp(client=client, resume_session_id=sid)
    errors = []

    async def stale(**kwargs):
        app.client.selection.revision += 1
        raise OSError("previous session")

    async with run_ready_app(app) as pilot:
        revision = app.client.selection.revision
        monkeypatch.setattr(app.client.sessions, "list_sessions", stale)
        monkeypatch.setattr(app.window, "notify_error", lambda title, exc: errors.append(title))
        await pilot.press("@", *"session", "enter")
        await wait_for_worker_group(app, pilot, group="reference-options")
        assert app.client.selection.revision > revision
        assert not app.query_one(CommandPopup).display
        assert errors == []


async def test_session_loading_blocks_navigation_and_selection(
    window_client, tmp_path, monkeypatch
):
    import asyncio

    from tests.tui.helpers import run_conversation, wait_for_worker_group

    client = await window_client(tmp_path, configured=True)
    sid = await run_conversation(client, "question")
    app = OuroTuiApp(client=client, resume_session_id=sid)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), 10)
        return ()

    async with run_ready_app(app) as pilot:
        monkeypatch.setattr(app.client.sessions, "list_sessions", delayed)
        try:
            await pilot.press("@", *"session", "enter")
            await asyncio.wait_for(started.wait(), 5)
            moves = []
            monkeypatch.setattr(app.query_one(CommandPopup), "navigate", moves.append)
            await pilot.press("down", "enter")
            assert not moves and app.window.reference_picker.loading
        finally:
            release.set()
            await wait_for_worker_group(app, pilot, group="reference-options")


def test_picker_limit_applies_to_direct_confirmation_and_multiselect(tmp_path):
    from ouro.tui.workspace.composer.catalog import TuiCommandArgument
    from ouro.tui.workspace.composer.session_picker import SessionPicker
    from ouro.tui.workspace.composer.skill_picker import SkillPicker

    file = AttachmentPicker(tmp_path, existing=16)
    path = tmp_path / "example"
    file.entries = (AttachmentEntry(path, False),)
    skill = SkillPicker(existing=16)
    session = SessionPicker(existing=16)
    skill.options["skill"] = object()
    session.options["sid"] = object()
    for picker, key in ((file, str(path)), (skill, "skill"), (session, "sid")):
        with pytest.raises(ValueError, match="at most"):
            picker.toggle(key)
        with pytest.raises(ValueError, match="at most"):
            picker.chosen(TuiCommandArgument(key, ""))
        assert not picker.selected

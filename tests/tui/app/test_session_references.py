import asyncio

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.drafts import TuiInputDraftStore
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.navigation import SessionNavigationPanel
from tests.tui.app.providers import BlockingStreamProvider
from tests.tui.helpers import run_conversation, run_ready_app, wait_for_worker_group, wait_until


async def branch(client, root, title):
    row = await client.request("POST", f"/v1/sessions/{root}/fork", kind="side")
    sid = row["session"]["meta"]["session_id"]
    await client.request("PATCH", f"/v1/sessions/{sid}/ui", title=title, title_source="user")
    return sid


async def pick(app, pilot, expected, *, main=None):
    composer = app.query_one(Composer)
    composer.move_cursor((0, 0))
    await pilot.press("@", *"session", "enter")
    await wait_for_worker_group(app, pilot, group="reference-options")
    popup = app.query_one(CommandPopup)
    assert {arg.value for arg in popup.choices.arguments} == expected
    assert all(
        arg.label and "idle" in arg.description or "running" in arg.description
        for arg in popup.choices.arguments
    )
    if main is not None:
        assert popup.choices.arguments[0].value == main
    if len(expected) == 2:
        await pilot.press("space", "down", "space")
    await pilot.press("enter")
    assert {s.session_id for s in composer.input_content.sessions} == expected


async def test_session_chips_restore_after_switch_restart_and_edit(tmp_path, window_client):
    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "initial", title="Main")
    await run_conversation(client, "unrelated")
    side = await branch(client, root, "Findings")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_text("bring back")
        await pick(app, pilot, {side})
        original = composer.input_content
        assert original.text == "bring back" and "@Findings" in composer.text
        await app.workspace.sessions.open_session(side)
        sibling = await branch(client, side, "Other")
        composer.load_text("check both")
        await pick(app, pilot, {root, sibling}, main=root)
        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="run")
        await app.workspace.sessions.open_session(root)
        assert composer.input_content == original
    assert TuiInputDraftStore(tmp_path).load().content_for(root) == original
    client = await window_client(tmp_path)
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        assert composer.input_content == original
        for key in ("enter", "ctrl+g"):
            composer.load_input(original)
            await pilot.press(key)
            await wait_for_worker_group(app, pilot, group="run")
        with SQLiteStore(tmp_path) as store:
            messages = store.query.list_messages(root).messages
            side_messages = store.query.list_messages(side).messages
        assert len([m for m in side_messages if m.meta.semantic_tag == "session-reference"]) == 2
        assert [m.text for m in messages if m.role == "user"] == [
            "initial",
            "bring back",
            "bring back",
        ]
        visible = project_transcript_entries(messages)
        assert [e.text for e in visible if e.kind == "user"][-2:] == ["bring back\n@Findings"] * 2
        assert not any("check both" in e.text for e in visible)
        inspected = project_transcript_entries(messages, show_harness_messages=True)
        assert sum("check both" in e.text for e in inspected) == 1
        await app.workspace.commands.edit_message("#2")
        await pilot.pause()
        assert composer.input_content == original


@pytest.mark.parametrize(
    "key,mode,text",
    [("enter", "follow_up", "guide"), ("ctrl+g", "steer", "guide"), ("enter", "follow_up", "")],
)
async def test_session_chip_in_live_queue(tmp_path, window_client, key, mode, text):
    wire = BlockingStreamProvider()
    client = await window_client(tmp_path, configured=True, wire=wire)
    root = (await client.request("POST", "/v1/sessions", input={"text": "hold"}))["meta"][
        "session_id"
    ]
    await asyncio.wait_for(wire.first_chunk_sent.wait(), 5)
    side = await branch(client, root, "Review")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        try:
            composer = app.query_one(Composer)
            composer.load_text(text)
            await pick(app, pilot, {side})
            original = composer.input_content
            await pilot.press(key)
            panel = app.query_one(QueuedInputPanel)
            await wait_until(lambda: bool(panel.inputs), pilot, description="session in live queue")
            [item] = panel.inputs
            assert item.mode == mode and item.payload["text"] == text
            assert "@Review" in str(panel._content.content)
            if not text:
                await app.workspace.commands.unqueue_message(item.input_id)
                assert composer.input_content == original
                assert not await client.request("GET", f"/v1/sessions/{root}/inputs")
        finally:
            wire.release.set()
        await wait_for_worker_group(app, pilot, group="run")


async def test_standalone_session_reference_transcript_edit_and_fork(tmp_path, window_client):
    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "initial", title="Main")
    side = await branch(client, root, "Review")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        await pick(app, pilot, {side})
        original = composer.input_content
        assert original.text == ""
        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="run")
        await wait_until(
            lambda: len(app.workspace.completion.fork_arguments()) == 3,
            pilot,
            description="standalone reference receives a message number",
        )
        with SQLiteStore(tmp_path) as store:
            messages = store.query.list_messages(root).messages
        visible = project_transcript_entries(messages)
        [initial, receipt] = [e for e in visible if e.kind == "user"]
        assert initial.text == "initial" and receipt.text == "@Review"
        assert receipt.direct_user_input and receipt.message_id == messages[-2].message_id
        inspected = project_transcript_entries(messages, show_harness_messages=True)
        assert sum("No new messages" in e.text for e in inspected) == 1
        await app.workspace.commands.edit_message("#2")
        await pilot.pause()
        assert composer.input_content == original
        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="run")
        await wait_until(
            lambda: app.state.session.projection.activity.status == "completed",
            pilot,
            description="resubmitted standalone input",
        )
        await app.workspace.commands.fork_session("#2")
        await wait_until(
            lambda: app.client.selection.session_id != root, pilot, description="fork selected"
        )
        assert composer.input_content == original
        with SQLiteStore(tmp_path) as store:
            branch_messages = store.query.list_messages(app.client.selection.session_id).messages
            edited = store.query.list_messages(root).messages
        assert len(branch_messages) == 2 and len(edited) == 4
        assert edited[-2].message_id != receipt.message_id
        assert edited[-2].role == "harness"


async def test_cli_metadata_changes_reach_an_open_window(window_client, tmp_path):
    from ouro.cli.main import main

    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Before"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    async with run_ready_app(app) as pilot:
        for command, values in (("rename", ["After"]), ("archive", []), ("afk", ["on"])):
            assert (
                await asyncio.to_thread(
                    main, ["session", command, sid, *values, "--home", str(tmp_path), "--json"]
                )
                == 0
            )
        await wait_until(
            lambda: (
                app.state.session.title == "After"
                and app.state.session.approval_mode == "full_auto"
                and app.state.session.unattended
            ),
            pilot,
            description="CLI metadata on the live conversation",
        )
        assert not (await app.client.sessions.session_view(sid)).archived


async def test_navigation_tracks_external_side_conversation_changes(tmp_path, window_client):
    client = await window_client(tmp_path, configured=True)
    root = await run_conversation(client, "initial", title="Main")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        panel = app.query_one(SessionNavigationPanel)
        side = await branch(client, root, "External")
        await wait_until(
            lambda: side in panel.visible_related_session_ids, pilot, description="new side"
        )
        await client.request("PATCH", f"/v1/sessions/{side}/ui", archived=True)
        await wait_until(
            lambda: side not in panel.visible_related_session_ids,
            pilot,
            description="archived side",
        )


async def test_running_side_is_visible_from_idle_main(tmp_path, window_client):
    wire = BlockingStreamProvider()
    client = await window_client(tmp_path, configured=True, wire=wire)
    root = (await client.request("POST", "/v1/sessions", title="Main"))["meta"]["session_id"]
    side = await branch(client, root, "Review")
    app = OuroTuiApp(client=client, resume_session_id=root)
    async with run_ready_app(app) as pilot:
        try:
            await client.request("POST", f"/v1/sessions/{side}/inputs", payload={"text": "working"})
            await wait_until(
                lambda: any(
                    s.session_id == side and s.catalog_status == "running"
                    for s in app.state.session.side_sessions
                ),
                pilot,
                description="side streaming",
            )
        finally:
            wire.release.set()

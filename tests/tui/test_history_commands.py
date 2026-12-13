import asyncio

from ouro.adapters.sqlite import SQLiteStore
from ouro.serialization.input import InputContent
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import run_conversation, run_ready_app, wait_for_workers, wait_until


async def command(app, pilot, value, *, attachments=(), skills=()):
    async with asyncio.timeout(10):
        startup = tuple(worker for worker in app.workers if worker.name == "tui-start")
        if startup:
            await wait_for_workers(app, startup)
    composer = app.query_one(Composer)
    async with asyncio.timeout(10):
        while composer.disabled:
            await pilot.pause()
    assert not composer.disabled
    composer.load_input(
        InputContent(
            text=value,
            skills=tuple(
                item.model_copy(update={"text_offset": min(item.text_offset, len(value))})
                for item in skills
            ),
            attachments=tuple(
                item.model_copy(update={"text_offset": len(value)}) for item in attachments
            ),
        ),
        context_element=composer.context_element,
    )
    composer.focus()
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()
    async with asyncio.timeout(10):
        workers = tuple(
            worker
            for worker in app.workers
            if worker.group in {"composer-command", "session-history"}
        )
        if workers:
            await wait_for_workers(app, workers)
    await pilot.pause()


async def test_edit_numbered_message_replaces_suffix_on_submit(tmp_path, window_client):
    client = await window_client(tmp_path, configured=True)
    sid = await run_conversation(client, "first question")
    for text in ("second question", "third question"):
        receipt = await client.request("POST", f"/v1/sessions/{sid}/inputs", payload={"text": text})
        await client.follow_input(sid, receipt["input_id"])
    app = OuroTuiApp(client=client, resume_session_id=sid)
    async with run_ready_app(app) as pilot:
        with SQLiteStore(tmp_path) as store:
            before = store.query.list_messages(sid).messages
        await command(app, pilot, "/edit #2")
        composer = app.query_one(Composer)
        await wait_until(
            lambda: "Edit Message" in composer.text, pilot, description="editing a past input"
        )
        assert composer.text.rstrip() == "second question\nEdit Message"
        with SQLiteStore(tmp_path) as store:
            assert store.query.list_messages(sid).messages == before
        await pilot.press("ctrl+home", *"revised", "space", "enter")
        await wait_until(
            lambda: (
                app.query_one(ConversationView).user_turn_summaries()
                == ("first question", "revised second question")
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="edited run completed",
        )
        with SQLiteStore(tmp_path) as store:
            after = store.query.list_messages(sid).messages
            assert store.query.get_session(sid).state.history_epoch == 1
            assert after[:2] == before[:2]
            assert {m.message_id for m in after}.isdisjoint(m.message_id for m in before[2:])

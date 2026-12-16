import asyncio

from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.conversation.history import ConversationHistory
from tests.tui.helpers import (
    resize_terminal,
    run_conversation,
    run_ready_app,
    seed_history,
    wait_until,
)


async def test_context_resize_and_right_click_preserve_full_preview(
    tmp_path, monkeypatch, window_client
):
    client = await window_client(tmp_path, configured=True)
    question = "Verify the entire document, including the punctuation at the end."
    sid = await run_conversation(client, question)
    app = OuroTuiApp(client=client, resume_session_id=sid)
    copied = []
    async with run_ready_app(app, size=(36, 32)) as pilot:
        monkeypatch.setattr(app.screen, "_clipboard_writer", copied.append)
        history = app.query_one(ConversationHistory)
        await app.workspace.commands.dispatch_command("/context")
        await wait_until(
            lambda: history.buffer.last_entry_kind == "command" and history.render_complete,
            pilot,
            description="narrow context preview",
        )
        source = history.entries[-1].text
        start = next(i for i, row in enumerate(history.buffer.lines) if "[SYSTEM]" in row.text)
        rows = history.buffer.lines[start : start + len(source.splitlines())]
        for heading in ("[MESSAGES]", "[TOOLS]"):
            assert heading in rows[source.splitlines().index(heading)].text
        y = next(i for i, row in enumerate(rows, start) if "- User: " in row.text)
        clipped = history.buffer.lines[y].text
        assert clipped.rstrip().endswith("...")
        history.scroll_to(y=y, animate=False, immediate=True)
        await pilot.pause()
        await pilot.click(
            history, offset=(clipped.index("- User:"), y - history.scroll_offset.y), button=3
        )
        await wait_until(lambda: copied == [source], pilot, description="full context copied")
        assert f"- User: {question}" in copied[0]

        await resize_terminal(pilot, 100, 32)
        await history.wait_until_rendered()
        assert f"- User: {question}" in history.rendered_text


async def test_context_query_does_not_publish_after_switching_conversations(
    tmp_path, monkeypatch, window_client
):
    client = await window_client(tmp_path, configured=True)
    other = seed_history(tmp_path, "Other", ())
    first = await run_conversation(client, "First conversation")
    app = OuroTuiApp(client=client, resume_session_id=first)
    async with run_ready_app(app):
        started, release = asyncio.Event(), asyncio.Event()
        query = app.client.sessions.session_context_preview

        async def delayed(session_id):
            started.set()
            await release.wait()
            return await query(session_id)

        monkeypatch.setattr(app.client.sessions, "session_context_preview", delayed)
        await app.workspace.commands.dispatch_command("/context")
        await asyncio.wait_for(started.wait(), 5)
        try:
            await app.workspace.sessions.open_session(other)
        finally:
            release.set()
        for worker in tuple(app.workers):
            if worker.group == "session-context":
                await worker.wait()
        assert not any(
            entry.kind == "command" for entry in app.query_one(ConversationHistory).entries
        )

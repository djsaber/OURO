import asyncio
from unittest.mock import patch

from rich.color import Color

from ouro.core.messages import ImageContent, MessageRecord, TextContent
from ouro.core.provider import ProviderStreamEvent, ToolCallDelta
from ouro.providers import FauxProvider
from ouro.tools import builtin_tools
from ouro.tui.app import OuroTuiApp
from ouro.tui.composer.input import Composer
from ouro.tui.conversation.history import ConversationHistory
from tests.tui.helpers import resize_terminal, run_ready_app, two_route_application, wait_until


async def test_context_command_previews_the_saved_request_without_replaying_it(tmp_path):
    application = two_route_application(tmp_path)
    runtime = application.runtime
    runtime.adapter.model.supports_image_input = True

    def call(index, call_id, name, arguments):
        return ProviderStreamEvent(
            type="tool_call_delta",
            tool_call_delta=ToolCallDelta(
                index=index, id_delta=call_id, name_delta=name, arguments_delta=arguments
            ),
        )

    runtime.adapter.provider = FauxProvider(
        event_batches=[
            [
                call(0, "read-ok", "Read", '{"path":"sample.txt"}'),
                call(1, "glob", "Glob", '{"pattern":"*.txt"}'),
                call(2, "read-failed", "Read", '{"path":"missing.txt"}'),
                ProviderStreamEvent(type="done"),
            ],
            [
                ProviderStreamEvent(type="text_delta", text="Again"),
                call(0, "read-again", "Read", '{"path":"sample.txt"}'),
                ProviderStreamEvent(type="done"),
            ],
            [
                ProviderStreamEvent(type="text_delta", text="Read it."),
                ProviderStreamEvent(type="done"),
            ],
            [
                ProviderStreamEvent(type="text_delta", text="Last reply."),
                ProviderStreamEvent(type="done"),
            ],
        ]
    )
    for tool in builtin_tools():
        if tool.definition.name in {"Read", "Glob"}:
            runtime.tools.register(tool)
    (tmp_path / "sample.txt").write_text("private tool result", encoding="utf-8")
    first = await runtime.run("Read the file", workspace=tmp_path)
    session_id = first.session.session_id
    runtime.store.append_message(
        MessageRecord(
            session_id=session_id,
            role="harness",
            content=[
                TextContent(text="Observed\n"),
                ImageContent(uri="data:image/png;base64,aW1hZ2U=", media_type="image/png"),
            ],
        )
    )
    provider = runtime.adapter.provider
    with patch.object(provider, "stream", wraps=provider.stream) as send:
        second = await runtime.run("Next\nquestion", session_id=session_id)
    send.assert_called_once()
    request = send.call_args.kwargs
    assert second.run.status == "completed"
    context = runtime.sessions.context(session_id).provider_context
    assert context.system_prompt == request["system_prompt"]
    assert context.messages == request["messages"]
    assert context.tools == request["tools"]
    assert any("private tool result" in m.text_content for m in request["messages"])
    assert request["tools"][0]["parameters_schema"]
    before = runtime.store.load_session(session_id)
    other = runtime.sessions.create(title="Empty").session
    app = OuroTuiApp(application=application, resume_session_id=session_id)

    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        history = app.query_one(ConversationHistory)

        async def submit(value, kind):
            composer.load_command(value)
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(
                lambda: bool(history.entries) and history.entries[-1].kind == kind,
                pilot,
                description=f"{value} output",
            )
            return history.entries[-1].text

        output = await submit("/context", "command")
        messages = (
            "- User: Read the file\n- Assistant: \n- Tool: [Read] [Glob] [Read]\n"
            "- Assistant: Again\n- Tool: [Read]\n"
            "- Assistant: Read it.\n- User: Observed [image]\n"
            "- User: Next question\n- Assistant: Last reply."
        )
        sections, tools = output.rsplit("\n\n[TOOLS]\n", 1)
        assert sections == f"[SYSTEM]\n{request['system_prompt']}\n\n[MESSAGES]\n{messages}"
        assert tools.splitlines() == [
            f"- {tool['name']}: {' '.join(tool['description'].splitlines())}"
            for tool in request["tools"]
        ]
        await wait_until(
            lambda: history.render_complete, pilot, description="context preview colors"
        )

        def colors_in(text):
            row = next(line for line in reversed(history.lines) if text in line.text)
            start = row.text.index(text)
            colors = [segment.style.color for segment in row for _ in segment.text]
            return colors[start : start + len(text)]

        accent = Color.parse(app.tui_theme.accent)
        body = Color.parse(app.tui_theme.text_lowlight)
        failure = Color.parse(app.tui_theme.failure)
        for label in ("[SYSTEM]", "[MESSAGES]", "[TOOLS]"):
            assert colors_in(label) == [accent] * len(label)
        assert colors_in("User: Next question") == [accent] * len("User:") + [body] * len(
            " Next question"
        )
        batch = "- Tool: [Read] [Glob] "
        assert colors_in(batch + "[Read]") == [body] * len(batch) + [failure] * len("[Read]")
        assert set(colors_in("- Tool: [Read]")) == {body}
        assert runtime.store.load_session(session_id) == before
        await app._open_session(other.session_id)
        assert "No model request" in await submit("/context", "notice")
        assert await submit(f"/context {session_id}", "command") == output
        assert app._visible_session_id() == other.session_id
        assert runtime.sessions.context(other.session_id) is None


async def test_context_resize_and_right_click_preserve_full_preview(tmp_path, monkeypatch):
    application = two_route_application(tmp_path)
    question = "请核对文件的完整内容以及末尾的标点符号。"
    result = await application.runtime.run(question)
    app = OuroTuiApp(application=application, resume_session_id=result.session.session_id)
    copied = []
    async with run_ready_app(app, size=(36, 32)) as pilot:
        monkeypatch.setattr(app.screen, "_clipboard_writer", copied.append)
        history = app.query_one(ConversationHistory)
        await app._dispatch_command("/context")
        await wait_until(
            lambda: history.last_entry_kind == "command" and history.render_complete,
            pilot,
            description="narrow context preview",
        )
        source = history.entries[-1].text
        start = next(i for i, row in enumerate(history.lines) if "[SYSTEM]" in row.text)
        rows = history.lines[start : start + len(source.splitlines())]
        for heading in ("[MESSAGES]", "[TOOLS]"):
            assert heading in rows[source.splitlines().index(heading)].text
        y = next(i for i, row in enumerate(rows, start) if "- User: " in row.text)
        clipped = history.lines[y].text
        assert clipped.rstrip().endswith("...")
        await pilot.click(history, offset=(clipped.index("- User:"), y), button=3)
        await wait_until(lambda: copied == [source], pilot, description="full context copied")
        assert f"- User: {question}" in copied[0]

        await resize_terminal(pilot, 100, 32)
        await history.wait_until_rendered()
        assert f"- User: {question}" in history.rendered_text


async def test_context_query_does_not_publish_after_switching_conversations(tmp_path, monkeypatch):
    application = two_route_application(tmp_path)
    first = await application.runtime.run("First conversation")
    other = application.runtime.sessions.create().session
    app = OuroTuiApp(application=application, resume_session_id=first.session.session_id)
    async with run_ready_app(app):
        started, release = asyncio.Event(), asyncio.Event()
        query = app._controller.session_context_preview

        async def delayed(session_id):
            started.set()
            await release.wait()
            return await query(session_id)

        monkeypatch.setattr(app._controller, "session_context_preview", delayed)
        await app._dispatch_command("/context")
        await asyncio.wait_for(started.wait(), 5)
        try:
            await app._open_session(other.session_id)
        finally:
            release.set()
        for worker in tuple(app.workers):
            if worker.group == "session-context":
                await worker.wait()
        assert not any(
            entry.kind == "command" for entry in app.query_one(ConversationHistory).entries
        )

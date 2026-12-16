import asyncio
import threading

import pytest
from textual import events

import ouro.tui.workspace.conversation.layout as history_module
from ouro.kernel.errors import MissingRecordError
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import run_ready_app, wait_until


def detached_history(home, count, *, answer=None):
    from ouro.adapters.sqlite import SQLiteStore
    from ouro.kernel.message import MessageRecord as Message
    from ouro.kernel.run import RunRecord as Run
    from ouro.kernel.session import SessionFork, SessionMeta, SessionUiMeta

    with SQLiteStore(home) as store:
        source = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        messages = [
            Message("user", f"message {i}", meta={"session_input_source": "user"})
            for i in range(count)
        ]
        if answer:
            messages.append(Message("assistant", answer))
        run = store.ledger.start_run(
            source, Run(source, 0), consumed_input_ids=(), messages=tuple(messages)
        )
        store.ledger.finish_run(source, run.transition("completed"))
        session = store.ledger.create_session(
            SessionMeta(), SessionUiMeta(title="Windowed history"), fork=SessionFork(source, None)
        )
        rows = store.query.list_messages(session.meta.session_id, limit=len(messages) or 1).messages
        return session.meta, rows


async def test_return_to_oldest_cached_session_keeps_reading_position(window_client, tmp_path):
    sessions = [detached_history(tmp_path, 40)[0].session_id for _ in range(4)]
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(80, 24)) as pilot:
        conversation = app.query_one(ConversationView)
        history = app.query_one(ConversationHistory)
        await app.workspace.sessions.open_session(sessions[0])
        await history.wait_until_rendered()
        await pilot.pause()
        conversation.scroll_to_user_turn(10)
        await pilot.pause()
        position = conversation.scroll_y
        assert 0 < position < conversation.max_scroll_y
        for sid in (*sessions[1:], sessions[0]):
            await app.workspace.sessions.open_session(sid)
            await history.wait_until_rendered()
        await pilot.pause()
        assert conversation.scroll_y == position


@pytest.mark.parametrize("long_answer", [False, True])
async def test_first_history_frame_is_the_latest_window_not_a_replay(
    window_client, tmp_path, monkeypatch, long_answer
):
    answer = "\n\n".join(f"Answer paragraph {i}" for i in range(400)) if long_answer else None
    session, _messages = detached_history(tmp_path, 405, answer=answer)
    last_text = "Answer paragraph 399" if long_answer else "message 404"
    expected_entries = 599 if long_answer else 200
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = threading.Event(), threading.Event()
    render = history_module._render_entry_requests
    calls = 0
    frames = []

    def held_render(requests, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            assert release.wait(10)
        return render(requests, **kwargs)

    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        conversation = app.query_one(ConversationView)

        def record_frame():
            if history.buffer.lines:
                frames.append(
                    (history.rendered_text, conversation.scroll_y, conversation.max_scroll_y)
                )

        monkeypatch.setattr(history_module, "_render_entry_requests", held_render)
        monkeypatch.setattr(app, "post_display_hook", record_frame)
        try:
            await app.workspace.sessions.open_session(session.session_id)
            assert await asyncio.to_thread(entered.wait, 5)
            await pilot.pause()
            assert not history.buffer.lines
            await pilot.press("x")
            assert app.query_one(Composer).text == "x"
        finally:
            release.set()
        await history.wait_until_rendered()
        await wait_until(lambda: bool(frames), pilot, description="latest history frame")
        assert frames
        assert all(last_text in text and y == bottom for text, y, bottom in frames)
        assert len(history.entries) == expected_entries
        assert app.state.history.next_before_seq is not None


async def test_view_commit_uses_prepared_policy_and_reasoning_facts(
    window_client, tmp_path, monkeypatch
):
    session, _messages = detached_history(tmp_path, 3)
    app = OuroTuiApp(client=await window_client(tmp_path))
    reads = []
    async with run_ready_app(app):
        for name in ("session_approval_preset", "session_reasoning"):
            original = getattr(app.client, name)

            def record(operation, label):
                async def query():
                    reads.append(label)
                    return await operation()

                return query

            monkeypatch.setattr(app.client, name, record(original, name))
        await app.workspace.sessions.open_session(session.session_id)
        assert reads == []


async def test_numbered_navigation_loads_complete_history_before_resolving_numbers(
    window_client, tmp_path
):
    session, messages = detached_history(tmp_path, 405)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    async with run_ready_app(app) as pilot:
        app.workspace.history.navigate_to("#1")
        async with asyncio.timeout(15):
            while app.workspace.history.history_loading:
                await pilot.pause()
        assert not app.state.history.load_failed
        assert app.state.history.next_before_seq is None
        assert [option.value for option in app.workspace.completion.user_message_arguments()] == [
            f"#{index}" for index in range(1, 406)
        ]
        history = app.query_one(ConversationHistory)
        assert [entry.text for entry in history.entries] == [message.text for message in messages]
        await pilot.pause()
        assert app.query_one(ConversationView).scroll_y == history.buffer.user_lines[0]


async def test_numbered_navigation_extends_an_inflight_earlier_page(
    window_client, tmp_path, monkeypatch
):
    session, messages = detached_history(tmp_path, 605)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    started, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        original = app.client.sessions.history_window

        async def held(*args, **kwargs):
            started.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.client.sessions, "history_window", held)
        await app.query_one(ConversationHistory).wait_until_rendered()
        await pilot.pause()
        app.query_one(ConversationView).scroll_to(y=0, animate=False)
        await asyncio.wait_for(started.wait(), 5)
        app.workspace.history.navigate_to("#1")
        release.set()
        async with asyncio.timeout(15):
            while app.workspace.history.history_loading:
                await pilot.pause()
        history = app.query_one(ConversationHistory)
        assert len(history.entries) == len(messages)
        assert app.state.history.next_before_seq is None
        await pilot.pause()
        assert app.query_one(ConversationView).scroll_y == history.buffer.user_lines[0]


@pytest.mark.parametrize("paging", ["page", "arrow"])
async def test_scrolling_to_history_start_loads_one_page_and_preserves_viewport(
    window_client, tmp_path, monkeypatch, paging
):
    session, _messages = detached_history(tmp_path, 605)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        conversation = app.query_one(ConversationView)
        await history.wait_until_rendered()
        await pilot.pause()
        assert len(history.entries) == 200
        initial_widgets = set(conversation.query("*"))
        original = app.client.sessions.history_window

        async def held(*args, **kwargs):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.client.sessions, "history_window", held)
        conversation.scroll_to(y=0, animate=False)
        await asyncio.wait_for(entered.wait(), 5)
        try:
            for _ in range(3):
                conversation.post_message(
                    events.MouseScrollUp(conversation, 0, 0, 0, -1, 0, False, False, False)
                )
            await pilot.pause()
            assert calls == 1
            assert len(history.entries) == 200
        finally:
            release.set()
        async with asyncio.timeout(10):
            while app.workspace.history.history_loading:
                await pilot.pause()
        await pilot.pause()
        assert calls == 1
        assert len(history.entries) == 400
        assert conversation.scroll_y == history.buffer.user_lines[200]
        assert history.entries[200].text == "message 405"

        conversation.scroll_to(y=1, animate=False)
        await pilot.pause()
        if paging == "page":
            conversation.action_page_up()
        else:
            conversation.action_scroll_up()
        async with asyncio.timeout(10):
            while len(history.entries) != 600 or app.workspace.history.history_loading:
                await pilot.pause()
        await pilot.pause()
        assert calls == 2
        assert conversation.scroll_y == history.buffer.user_lines[200]
        assert set(conversation.query("*")) == initial_widgets


async def test_previous_user_navigation_crosses_an_older_page(window_client, tmp_path, monkeypatch):
    session, _messages = detached_history(tmp_path, 405)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        conversation = app.query_one(ConversationView)
        await history.wait_until_rendered()
        await pilot.pause()
        original = app.client.sessions.history_window

        async def held(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.client.sessions, "history_window", held)
        conversation.scroll_to_user_turn(0)
        await asyncio.wait_for(entered.wait(), 5)
        app.workspace.history.action_previous_user_message()
        release.set()
        async with asyncio.timeout(10):
            while app.workspace.history.history_loading:
                await pilot.pause()
        await pilot.pause()
        assert len(history.entries) == 400
        assert history.entries[199].text == "message 204"
        assert conversation.scroll_y == history.buffer.user_lines[199]


@pytest.mark.parametrize("target", ["bottom", "previous", "next"])
async def test_local_navigation_supersedes_a_pending_full_history_jump(
    window_client, tmp_path, monkeypatch, target
):
    session, _messages = detached_history(tmp_path, 605)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        conversation = app.query_one(ConversationView)
        await history.wait_until_rendered()
        conversation.scroll_to_user_turn(10)
        await pilot.pause()
        original = app.client.sessions.history_window

        async def held(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.client.sessions, "history_window", held)
        app.workspace.history.navigate_to("#1")
        await asyncio.wait_for(entered.wait(), 5)
        if target == "bottom":
            app.workspace.history.navigate_to("bottom")
        elif target == "previous":
            app.workspace.history.action_previous_user_message()
        else:
            app.workspace.history.action_next_user_message()
        release.set()
        async with asyncio.timeout(10):
            while app.workspace.history.history_loading:
                await pilot.pause()
        await pilot.pause()
        assert len(history.entries) == 400
        if target == "bottom":
            assert conversation.held_scroll_y() is None
            assert conversation.scroll_y == conversation.max_scroll_y
        else:
            assert (
                conversation.scroll_y
                == history.buffer.user_lines[209 if target == "previous" else 211]
            )


async def test_upward_scroll_retries_a_failed_page_without_automatic_retry(
    window_client, tmp_path, monkeypatch
):
    session, _messages = detached_history(tmp_path, 405)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    calls = 0
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        conversation = app.query_one(ConversationView)
        await history.wait_until_rendered()
        await pilot.pause()
        original = app.client.sessions.history_window

        async def fail_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("Temporary page read failure")
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.client.sessions, "history_window", fail_once)
        conversation.scroll_to(y=1, animate=False)
        await pilot.pause()
        conversation.action_scroll_up()
        async with asyncio.timeout(10):
            while not app.state.history.load_failed or app.workspace.history.history_loading:
                await pilot.pause()
        await pilot.pause()
        assert calls == 1
        assert len(history.entries) == 200
        conversation.post_message(
            events.MouseScrollUp(conversation, 0, 0, 0, -1, 0, False, False, False)
        )
        async with asyncio.timeout(10):
            while len(history.entries) != 400 or app.workspace.history.history_loading:
                await pilot.pause()
        await pilot.pause()
        assert calls == 2
        assert not app.state.history.load_failed
        assert conversation.scroll_y == history.buffer.user_lines[200]


async def test_failed_selection_releases_inflight_history_request(
    window_client, tmp_path, monkeypatch
):
    session, _messages = detached_history(tmp_path, 605)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    started, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        original = app.client.sessions.history_window

        async def held(*args, **kwargs):
            started.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.client.sessions, "history_window", held)
        app.workspace.history.request_earlier_history()
        await asyncio.wait_for(started.wait(), 5)
        with pytest.raises(MissingRecordError):
            await app.workspace.sessions.open_session("missing-session")
        release.set()
        await app.workspace.history.runner.wait()
        assert not app.workspace.history.history_loading
        app.workspace.history.request_earlier_history()
        async with asyncio.timeout(15):
            while app.workspace.history.history_loading:
                await pilot.pause()
        assert len(app.query_one(ConversationHistory).entries) == 400


async def test_relative_user_navigation_uses_history_coordinates(window_client, tmp_path):
    session, _messages = detached_history(tmp_path, 405)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        await history.wait_until_rendered()
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        conversation.release_anchor()
        conversation.scroll_to_user_turn(10)
        await pilot.pause()
        position = conversation.scroll_y
        conversation.scroll_to_previous_turn()
        await pilot.pause()
        assert conversation.scroll_y == position - (
            history.buffer.user_lines[10] - history.buffer.user_lines[9]
        )
        conversation.scroll_to_next_turn()
        await pilot.pause()
        assert conversation.scroll_y == position


async def test_page_keys_move_by_one_viewport_without_animation(
    window_client, tmp_path, monkeypatch
):
    session, _messages = detached_history(tmp_path, 30)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        conversation = app.query_one(ConversationView)
        await history.wait_until_rendered()
        conversation.focus()
        conversation.scroll_to(y=100, animate=False)
        await pilot.pause()
        start = conversation.scroll_y
        page_height = conversation.scrollable_content_region.height

        def forbid_animation(*args, **kwargs):
            pytest.fail("Page navigation started a scrolling animation")

        monkeypatch.setattr(conversation, "animate", forbid_animation)
        await pilot.press("pageup")
        assert conversation.scroll_y == start - page_height
        await pilot.press("pagedown")
        assert conversation.scroll_y == start


async def test_older_page_finishing_after_a_switch_cannot_mutate_the_new_view(
    window_client, tmp_path, monkeypatch
):
    session, _messages = detached_history(tmp_path, 405)
    other, _ = detached_history(tmp_path, 0)
    app = OuroTuiApp(client=await window_client(tmp_path), resume_session_id=session.session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app):
        original = app.client.sessions.history_window

        async def held(*args, **kwargs):
            page = await original(*args, **kwargs)
            entered.set()
            await release.wait()
            return page

        monkeypatch.setattr(app.client.sessions, "history_window", held)
        loading = asyncio.create_task(
            app.workspace.history.prepend_history_window(app.state.session.revision)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await app.workspace.sessions.open_session(other.session_id)
        finally:
            release.set()
        assert not await loading
        assert app.state.session.projection.session_id == other.session_id
        assert not app.query_one(ConversationHistory).entries
        assert app.state.history.next_before_seq is None

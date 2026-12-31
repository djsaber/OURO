import asyncio

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionFork, SessionListQuery, SessionMeta, SessionUiMeta
from tests.app.support import Harness, Host, Runtime


@pytest.fixture
def services(tmp_path):
    with SQLiteStore(tmp_path) as store:
        yield store, Harness(store, Host(None), Runtime()).sessions


def seed(store, sid, messages):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages)
    store.ledger.finish_run(sid, run.transition("completed"))


def test_creation_distinguishes_absent_title_from_explicit_placeholder_text(services):
    store, sessions = services
    unnamed = sessions.create(SessionMeta(), SessionUiMeta())
    explicit = sessions.create(SessionMeta(), SessionUiMeta("New conversation"))
    assert unnamed.ui.title == explicit.ui.title == "New conversation"
    assert unnamed.ui.title_source == "placeholder"
    assert explicit.ui.title_source == "fallback"
    assert store.query.get_session(unnamed.meta.session_id).ui == unnamed.ui
    assert {row.ui.title_source for row in sessions.list(SessionListQuery())} == {
        "placeholder",
        "fallback",
    }


@pytest.mark.parametrize("source", ["fallback", "user", "generated"])
def test_assigned_title_matching_placeholder_survives_first_message(services, source):
    store, sessions = services
    named = sessions.create(SessionMeta(), SessionUiMeta("New conversation", source))
    seed(store, named.meta.session_id, (MessageRecord("user", "New topic"),))
    assert sessions.get(named.meta.session_id).ui == named.ui


async def test_generated_title_uses_only_the_first_twenty_messages(services):
    store, sessions = services
    sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
    seed(store, sid, tuple(MessageRecord("user", str(i)) for i in range(30)))

    async def generator(_session, messages):
        assert [item.text for item in messages] == [str(i) for i in range(20)]
        return "  Generated\n title  "

    result = await sessions.generate_title(sid, generator)
    assert result.session.ui.title == "Generated title"
    assert result.session.ui.title_source == "generated"
    assert result.diagnostic is None


async def test_rename_at_generator_write_boundary_wins_without_another_write(services, monkeypatch):
    store, sessions = services
    sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
    save = store.ledger.update_metadata
    renamed = []

    def rename_first(session_id, **kwargs):
        renamed.append(save(sid, ui={"title": "My title", "title_source": "user"}))
        return save(session_id, **kwargs)

    async def generator(_session, _messages):
        monkeypatch.setattr(store.ledger, "update_metadata", rename_first)
        return "Generated title"

    result = await sessions.generate_title(sid, generator)
    assert result.session == renamed[0] == store.query.get_session(sid)
    assert result.session.ui.title == "My title"


async def test_generator_failure_reports_current_user_title(services):
    _, sessions = services
    sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id

    async def generator(_session, _messages):
        sessions.update_ui(sid, {"title": "My title", "title_source": "user"})
        raise RuntimeError("Generation failed")

    result = await sessions.generate_title(sid, generator)
    assert result.session.ui.title == "My title"
    assert result.session.ui.title_source == "user"
    assert result.diagnostic == "session_title_generation_failed"


async def test_generation_does_not_apply_a_result_from_withdrawn_history(services):
    store, sessions = services
    sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
    message = MessageRecord("user", "Original topic")
    seed(store, sid, (message,))

    async def generator(_session, _messages):
        sessions.truncate(sid, message.message_id, message.message_id)
        return "Stale generated title"

    result = await sessions.generate_title(sid, generator)
    assert result.session.ui.title == "Original topic"
    assert result.session.state.history_epoch == 1
    assert result.diagnostic == "session_title_update_deferred"


@pytest.mark.parametrize("generated", [" \n ", "x" * 161])
async def test_invalid_generated_title_preserves_placeholder(services, generated):
    store, sessions = services
    session = sessions.create(SessionMeta(), SessionUiMeta())
    sid = session.meta.session_id

    async def generator(_session, _messages):
        return generated

    result = await sessions.generate_title(sid, generator)
    assert result.session == session
    assert result.diagnostic == "session_title_generation_failed"
    assert store.query.get_session(sid).ui.title_source == "placeholder"


@pytest.mark.parametrize("start_at_write", [True, False])
async def test_busy_session_defers_generated_title(services, start_at_write):
    store, sessions = services
    sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id

    def start():
        store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())

    if not start_at_write:
        start()

    async def generator(_session, _messages):
        assert start_at_write
        start()
        return "Generated title"

    result = await sessions.generate_title(sid, generator)
    assert result.session.ui.title_source == "placeholder"
    assert result.session.state.active_run_id
    assert result.diagnostic == "session_title_update_deferred"


async def test_generated_side_title_notifies_main_navigation(services):
    store, sessions = services
    root = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
    seed(store, root, (MessageRecord("user", "First"), MessageRecord("assistant", "Ready")))
    side = sessions.fork(SessionFork(root, None, "side"))[0].meta.session_id

    async def title(*args):
        return "Follow-up"

    with sessions.observe(root) as events:
        await events.get()
        result = await sessions.generate_title(side, title)
        assert result.session.ui.title == "Follow-up"
        assert (await asyncio.wait_for(events.get(), 2)).kind == "agents"

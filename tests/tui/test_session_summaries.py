from ouro.tui.workspace.composer.catalog import matching_commands, resolve_command


async def wait_for_summary(app):
    for worker in tuple(app.workers):
        if worker.group == "session-summary":
            await worker.wait()


def test_summary_command_is_discoverable_without_arguments():
    assert [item.name for item in matching_commands("/summ")] == ["/summary"]
    command, argument = resolve_command("/summary")
    assert command is not None
    assert command.usage == "/summary"
    assert argument == ""


async def test_summary_command_shows_only_latest_summary_without_mutating_sessions(
    window_client, tmp_path
):
    from ouro.adapters.sqlite import SQLiteStore
    from ouro.kernel.context import CompactionRecord
    from ouro.kernel.message import MessageRecord
    from ouro.tui.app import OuroTuiApp
    from ouro.tui.workspace.conversation.history import ConversationHistory
    from tests.tui.helpers import run_ready_app, seed_history, wait_until

    sid = seed_history(
        tmp_path,
        "Summary",
        (
            MessageRecord("user", "First"),
            MessageRecord("assistant", "Answer"),
            MessageRecord("user", "Next"),
        ),
    )
    with SQLiteStore(tmp_path) as store:
        before = store.query.list_messages(sid).messages
        first = CompactionRecord(sid, 0, before[0].message_id, "Earlier summary")
        second = CompactionRecord(
            sid, 0, before[1].message_id, "Latest notes", previous_id=first.compaction_id
        )
        store.ledger.commit_compaction(sid, first)
        store.ledger.commit_compaction(sid, second)
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True), resume_session_id=sid)
    async with run_ready_app(app) as pilot:
        history = app.query_one(ConversationHistory)
        await app.workspace.commands.dispatch_command("/summary")
        await wait_until(
            lambda: history.buffer.last_entry_kind == "command",
            pilot,
            description="summary displayed",
        )
        output = history.entries[-1].text
        assert output.startswith("Latest session summary\n")
        assert first.compaction_id not in output and first.summary not in output
        assert f"{second.compaction_id} [active]" in output and second.summary in output
        assert app.state.session.visible_id == sid
    with SQLiteStore(tmp_path) as store:
        assert store.query.list_messages(sid).messages == before

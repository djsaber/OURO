import json

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.main import main
from ouro.kernel.context import CompactionRecord
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta


@pytest.mark.parametrize("json_mode", [False, True])
def test_summary_command_queries_all_saved_summaries(tmp_path, capsys, json_mode):
    with SQLiteStore(tmp_path) as store:
        session = store.ledger.create_session(
            SessionMeta(model_route="deleted/model"), SessionUiMeta()
        ).meta
        sid = session.session_id
        messages = tuple(MessageRecord("user", f"Message {i}") for i in range(5))
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
        )
        store.ledger.finish_run(sid, run.transition("completed"))
        records = []
        for index, text in enumerate(
            ("First summary\n[red]literal[/red]", "Second summary\nRetained facts.")
        ):
            count = 2 * (index + 1)
            record = CompactionRecord(
                sid,
                0,
                messages[count - 1].message_id,
                text,
                previous_id=records[-1].compaction_id if records else None,
                covered_message_count=count,
            )
            store.ledger.commit_compaction(sid, record)
            records.append(record)
        before = store.query.get_session(sid)
    args = ["session", "summary", sid, "--home", str(tmp_path)]

    assert main([*args, *(["--json"] if json_mode else [])]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    if json_mode:
        payload = json.loads(captured.out)
        assert payload["status"] == "ok"
        assert payload["session_id"] == session.session_id
        assert [item["summary"] for item in payload["summaries"]] == [r.summary for r in records]
        assert [item["active"] for item in payload["summaries"]] == [False, True]
    else:
        assert session.session_id in captured.out
        assert f"#1 {records[0].compaction_id} [inactive]" in captured.out
        assert f"#2 {records[1].compaction_id} [active]" in captured.out
        assert all(record.summary in captured.out for record in records)
    with SQLiteStore(tmp_path) as store:
        assert store.query.get_session(sid) == before
        assert store.query.list_compactions(sid) == records


@pytest.mark.parametrize("json_mode", [False, True])
def test_summary_command_reports_empty_and_missing_sessions(tmp_path, capsys, json_mode):
    with SQLiteStore(tmp_path) as store:
        session = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta
    options = ["--home", str(tmp_path), *(["--json"] if json_mode else [])]

    assert main(["session", "summary", session.session_id, *options]) == 0
    captured = capsys.readouterr()
    if json_mode:
        assert json.loads(captured.out)["summaries"] == []
    else:
        assert captured.out == f"No summaries for session {session.session_id}.\n"

    assert main(["session", "summary", "ses_missing", *options]) == 1
    captured = capsys.readouterr()
    if json_mode:
        payload = json.loads(captured.out)
        assert payload["status"] == "failed"
        assert payload["error_type"] == "SessionNotFoundError"
        assert captured.err == ""
    else:
        assert "session not found" in captured.err
        assert captured.out == ""

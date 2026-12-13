import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.commands.sessions import _print_compaction_result
from ouro.cli.main import main
from ouro.cli.parser import build_parser
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.message import MessageRecord as StoredMessage
from ouro.kernel.run import RunRecord as StoredRun
from ouro.kernel.session import (
    ActiveMode,
    ModeMutation,
    SessionFork,
    SessionMeta,
    SessionTreeQuery,
    SessionUiMeta,
)
from ouro.serialization.provider import ProviderStreamEvent
from tests.cli.engine_host import engine_host


def test_export_contains_canonical_harness_and_message_facts_without_commit_receipts(
    tmp_path, capsys
):
    path = tmp_path / "session.zip"
    with SQLiteStore(tmp_path) as store:
        session = store.ledger.create_session(SessionMeta(), SessionUiMeta())
        sid = session.meta.session_id
        message = StoredMessage("user", "input")
        run = store.ledger.start_run(
            sid, StoredRun(sid, 0), consumed_input_ids=(), messages=(message,)
        )
        mode = ActiveMode("goal", "owner", "activation", state={"objective": "Verify export"})
        store.ledger.commit_turn_step(
            sid, run, messages=(), mode_updates=(ModeMutation("goal", None, mode),)
        )
        store.ledger.finish_run(sid, run.transition("completed"))
    assert (
        main(
            [
                "data",
                "export",
                "--kind",
                "sessions",
                "--id",
                sid,
                "--path",
                str(path),
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    with ZipFile(path) as archive:
        tables = json.loads(archive.read("manifest.json"))["data"]["records"]
    assert tables["sessions"][0]["history_epoch"] == 0
    version = tables["sessions"][0]["mode_version"]
    assert version > 0
    active = next(row for row in tables["mode_versions"] if row["version"] == version)
    assert json.loads(active["modes_json"])[0]["state"] == mode.state
    assert "commits" not in tables
    assert tables["messages"][0]["message_id"] == message.message_id
    assert tables["messages"][0]["text_content"] == message.content


def test_session_list_shows_new_session(tmp_path, capsys) -> None:
    assert main(["run", "--print", "--home", str(tmp_path), "hello"]) == 0

    code = main(["session", "list", "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 0
    assert "Sessions:" in captured.out


def test_session_list_json(tmp_path, capsys) -> None:
    run_code = main(["run", "--json", "--home", str(tmp_path), "hello"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0

    code = main(["session", "list", "--home", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["status"] == "ok"
    session_ids = [session["session_id"] for session in payload["sessions"]]
    assert run_payload["session_id"] in session_ids
    session = next(
        entry for entry in payload["sessions"] if entry["session_id"] == run_payload["session_id"]
    )
    with SQLiteStore(tmp_path) as store:
        saved = store.query.get_session(run_payload["session_id"])
    assert session["current_model"] == saved.meta.model_route
    assert "current_provider" not in session
    assert "current_endpoint" not in session


def test_session_show(tmp_path, capsys) -> None:
    run_code = main(["run", "--json", "--home", str(tmp_path), "hello"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0

    code = main(["session", "show", run_payload["session_id"], "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 0
    assert run_payload["session_id"] in captured.out


def test_session_show_missing(tmp_path, capsys) -> None:
    code = main(["session", "show", "ses_missing", "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 1
    assert "session not found" in captured.err


def test_session_context_reports_latest_request_status_and_provider_content(
    tmp_path,
    capsys,
) -> None:
    assert main(["run", "--json", "--home", str(tmp_path), "hello context"]) == 0
    run_payload = json.loads(capsys.readouterr().out)
    session_id = run_payload["session_id"]

    assert main(["session", "context", session_id, "--home", str(tmp_path), "--json"]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["context_status"]["metrics"]["estimated_input_tokens"] > 0
    assert status_payload["context_status"]["context_id"].startswith("ctx_")
    assert status_payload["context_status"]["prepared_at"]
    assert status_payload["context_status"]["provider_reported_input_tokens"] is not None
    assert "provider_context" not in status_payload

    command = ["session", "context", session_id, "--home", str(tmp_path)]
    assert main(command) == 0
    summary = capsys.readouterr().out
    assert status_payload["context_status"]["context_id"] in summary
    assert "hello context" not in summary
    assert main([*command, "--content"]) == 0
    assert "hello context" in capsys.readouterr().out

    assert (
        main(
            [
                "session",
                "context",
                session_id,
                "--home",
                str(tmp_path),
                "--content",
                "--json",
            ]
        )
        == 0
    )
    content_payload = json.loads(capsys.readouterr().out)
    assert "<ouro-system-information>" in content_payload["provider_context"]["system_prompt"]
    assert content_payload["provider_context"]["messages"][0]["role"] == "user"
    assert content_payload["provider_context"]["messages"][0]["content"][0]["text"] == (
        "hello context"
    )
    assert len(content_payload["provider_context"]["messages"]) == 1
    assert "message_id" not in content_payload["provider_context"]["messages"][0]
    assert "context_digest" not in content_payload


def test_session_removal_reconfirms_a_side_created_after_preview(tmp_path, monkeypatch):
    with SQLiteStore(tmp_path) as store:
        source = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id

        def side(title):
            store.ledger.create_session(
                SessionMeta(), SessionUiMeta(title), fork=SessionFork(source, None, "side")
            )

        for index in range(4):
            side(f"Question {index}")
        original = {s.session_id for s in store.query.list_sessions(SessionTreeQuery(source))}
        prompts = []

        def confirm(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                side("New during confirmation")
                return "y"
            return "n"

        monkeypatch.setattr("builtins.input", confirm)
        assert main(["session", "remove", source, "--home", str(tmp_path)]) == 0
        assert len(prompts) == 2
        updated = {s.session_id for s in store.query.list_sessions(SessionTreeQuery(source))}
        assert len(updated - original) == 1 and original < updated
        assert all(identity in prompts[0] for identity in original)
        assert all(identity not in prompts[0] for identity in updated - original)
        assert all(identity in prompts[1] for identity in updated)


def test_session_remove_with_force(tmp_path, capsys) -> None:
    from ouro.serialization.input import InputContent
    from ouro.tui.workspace.composer.drafts import TuiInputDrafts, TuiInputDraftStore

    run_code = main(["run", "--json", "--home", str(tmp_path), "hello"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0

    drafts = TuiInputDraftStore(tmp_path)
    pending, _ = TuiInputDrafts().begin_submission(
        InputContent(text="unsent"), session_id=run_payload["session_id"], workspace=None
    )
    drafts.save(pending.remember(run_payload["session_id"], "discard").remember(None, "welcome"))
    raw = json.loads(drafts.path.read_text(encoding="utf-8"))
    raw["sessions"][0]["attachments"] = 42
    drafts.path.write_text(json.dumps(raw), encoding="utf-8")

    code = main(
        [
            "session",
            "remove",
            run_payload["session_id"],
            "--home",
            str(tmp_path),
            "--force",
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    assert "removed" in captured.out
    assert "Could not clear" not in captured.err
    assert drafts.load() == TuiInputDrafts().remember(None, "welcome")
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
        row = db.execute(
            "SELECT record_json FROM trash_records WHERE table_name='sessions'"
        ).fetchone()
        assert json.loads(row[0])["session_id"] == run_payload["session_id"]
        assert db.execute("SELECT count(*) FROM sessions").fetchone() == (0,)


def test_session_remove_child_cascades_tree_with_unreadable_delegation(tmp_path, capsys) -> None:
    with SQLiteStore(tmp_path) as store:
        root = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        run = store.ledger.start_run(root, StoredRun(root, 0), consumed_input_ids=(), messages=())
        link = store.delegations.create_delegation(
            DelegationRecord(
                root,
                root,
                run.run_id,
                "one",
                "Read",
                {"agent_id": "general", "name": "General", "description": "General child"},
            )
        )
        store.ledger.create_session(
            SessionMeta("child", "subagent", root, root, link.delegation_id), SessionUiMeta()
        )
        store.ledger.finish_run(root, run.transition("completed"))
    with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
        db.execute("UPDATE delegations SET definition_json=CAST(x'ff' AS TEXT)")
        assert (
            main(["session", "remove", "child", "--home", str(tmp_path), "--force", "--json"]) == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert set(result["removed"]) == {root, "child"}
        assert db.execute("SELECT count(*) FROM sessions").fetchone() == (0,)
        records = dict(
            db.execute(
                "SELECT table_name,record_json FROM trash_records WHERE trash_id=?",
                (result["trash_id"],),
            )
        )
        assert json.loads(records["delegations"])["definition_json"] == {"text_hex": "ff"}
        session_rows = db.execute(
            "SELECT record_json FROM trash_records WHERE trash_id=? AND table_name='sessions'",
            (result["trash_id"],),
        )
        assert {json.loads(row[0])["session_id"] for row in session_rows} == {root, "child"}


def test_session_rename_archive_pin_and_filtered_list(tmp_path, capsys) -> None:
    run_code = main(["run", "--json", "--home", str(tmp_path), "hello"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0
    session_id = run_payload["session_id"]

    assert main(["session", "rename", session_id, "Focused work", "--home", str(tmp_path)]) == 0
    capsys.readouterr()
    assert main(["session", "tags", session_id, "review", "urgent", "--home", str(tmp_path)]) == 0
    capsys.readouterr()
    assert main(["session", "pin", session_id, "--home", str(tmp_path)]) == 0
    capsys.readouterr()
    assert main(["session", "archive", session_id, "--home", str(tmp_path)]) == 0
    capsys.readouterr()

    code = main(
        [
            "session",
            "list",
            "--home",
            str(tmp_path),
            "--json",
            "--search",
            "focused",
            "--archived",
            "--pinned",
            "--tag",
            "review",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert [entry["session_id"] for entry in payload["sessions"]] == [session_id]
    assert payload["sessions"][0]["title_source"] == "user"
    assert payload["sessions"][0]["tags"] == ["review", "urgent"]


def test_session_list_maps_shell_friendly_status_and_sort_values() -> None:
    args = build_parser().parse_args(
        [
            "session",
            "list",
            "--status",
            "waiting-approval",
            "--sort",
            "created-desc",
        ]
    )

    assert args.statuses == ["waiting_approval"]
    assert args.sort == "created_desc"


def test_session_branch_command_uses_application_facade(tmp_path, capsys) -> None:
    run_code = main(["run", "--json", "--home", str(tmp_path), "branch me"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0
    session_id = run_payload["session_id"]

    with SQLiteStore(tmp_path) as store:
        branch_point = store.query.list_messages(session_id, limit=1).messages[0].message_id

    branch_code = main(
        [
            "session",
            "branch",
            session_id,
            branch_point,
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    branch_payload = json.loads(capsys.readouterr().out)
    assert branch_code == 0
    assert branch_payload["session"]["parent_session_id"] == session_id


def test_session_messages(tmp_path, capsys) -> None:
    run_code = main(["run", "--json", "--home", str(tmp_path), "hello"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0

    messages_code = main(
        ["session", "messages", run_payload["session_id"], "--home", str(tmp_path), "--json"]
    )
    messages_payload = json.loads(capsys.readouterr().out)
    assert messages_code == 0
    assert any(message["role"] == "user" for message in messages_payload["messages"])


def test_session_message_command_exposes_page_cursor(tmp_path, capsys) -> None:
    run_code = main(["run", "--json", "--home", str(tmp_path), "hello"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_code == 0

    command = [
        "session",
        "messages",
        run_payload["session_id"],
        "--home",
        str(tmp_path),
        "--limit",
        "1",
        "--json",
    ]
    cursor = None
    for role in ("user", "assistant"):
        args = [*command, "--cursor", str(cursor)] if cursor is not None else command
        assert main(args) == 0
        page = json.loads(capsys.readouterr().out)
        assert [message["role"] for message in page["messages"]] == [role]
        cursor = page["next_cursor"]
        assert (cursor is None) == (role == "assistant")


def _create_session_with_turns(home: Path, count: int) -> str:
    with SQLiteStore(home) as store:
        sid = store.ledger.create_session(
            SessionMeta(), SessionUiMeta("compact test")
        ).meta.session_id
        for i in range(count):
            run = store.ledger.start_run(
                sid,
                StoredRun(sid, 0),
                consumed_input_ids=(),
                messages=(StoredMessage("user", f"Question {i}?"),),
            )
            store.ledger.finish_run(
                sid,
                run.transition("completed"),
                messages=(StoredMessage("assistant", f"Reply {i}."),),
            )
        return sid


async def compact(home, sid, *options):
    events = [
        ProviderStreamEvent(type="text_delta", text="<summary>Condensed history.</summary>"),
        ProviderStreamEvent(type="done"),
    ]
    async with engine_host(home, [events]):
        return await asyncio.to_thread(
            main, ["session", "compact", sid, "--home", str(home), *options]
        )


async def test_session_compact_success(tmp_path, capsys) -> None:
    session_id = _create_session_with_turns(tmp_path, count=3)

    code = await compact(tmp_path, session_id)
    captured = capsys.readouterr()

    assert code == 0
    assert "Compaction completed" in captured.out
    assert "messages covered" in captured.out


def test_session_compact_skipped(monkeypatch, tmp_path, capsys) -> None:
    session_id = _create_session_with_turns(tmp_path, count=1)

    code = main(["session", "compact", session_id, "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 0
    assert "skipped" in captured.out.lower()


def test_session_compact_missing(monkeypatch, tmp_path, capsys) -> None:

    code = main(["session", "compact", "ses_missing", "--home", str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 1
    assert "session not found" in captured.err


async def test_session_compact_json(tmp_path, capsys) -> None:
    session_id = _create_session_with_turns(tmp_path, count=3)

    code = await compact(tmp_path, session_id, "--json")
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert code == 0
    assert payload["status"] == "ok"
    assert payload["session_id"] == session_id
    assert payload["skipped"] is False
    assert payload["compaction_id"] is not None
    assert payload["covered_message_count"] > 0


def test_session_compact_aborted_is_not_reported_as_skipped(capsys) -> None:
    result = {
        "run": {
            "run_id": "run_compaction_aborted",
            "session_id": "ses_compaction_aborted",
            "termination_reason": "aborted",
        },
        "compaction": None,
        "skipped": False,
    }

    assert _print_compaction_result(result, json_mode=False) == 0
    assert capsys.readouterr().out == "Compaction aborted: run_compaction_aborted\n"

    assert _print_compaction_result(result, json_mode=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "aborted"
    assert payload["skipped"] is False


def test_message_text_pagination_and_unprepared_context(tmp_path, capsys):
    sid = _create_session_with_turns(tmp_path, 1)
    options = [sid, "--home", str(tmp_path)]
    assert main(["session", "context", *options]) == 0
    assert "No Provider context has been prepared" in capsys.readouterr().out
    command = ["session", "messages", *options, "--limit", "1"]
    assert main(command) == 0
    assert capsys.readouterr().out.splitlines() == ["[user] Question 0?", "Next cursor: 1"]
    assert main([*command, "--cursor", "1"]) == 0
    assert capsys.readouterr().out.strip() == "[assistant] Reply 0."
    assert main([*command, "--cursor", "2"]) == 0
    assert capsys.readouterr().out.strip() == "No messages."


def test_catalog_identifies_unreadable_sessions_alongside_healthy_sessions(tmp_path, capsys):
    command = ["session", "list", "--home", str(tmp_path)]
    assert main(command) == 0
    assert capsys.readouterr().out.strip() == "No sessions."
    unreadable = _create_session_with_turns(tmp_path, 0)
    healthy = _create_session_with_turns(tmp_path, 1)
    with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
        db.execute("UPDATE sessions SET tags_json=x'80' WHERE session_id=?", (unreadable,))
    assert main(command) == 0
    output = capsys.readouterr().out
    assert f"{unreadable} unavailable" in output
    assert healthy in output
    assert main([*command, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["sessions"]
    sessions = {row["session_id"]: row for row in rows}
    assert sessions[unreadable]["health"] == "corrupt"
    assert sessions[unreadable]["status"] == "unavailable"
    assert sessions[healthy]["title"] == "compact test"

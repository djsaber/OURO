from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.bootstrap import build_engine
from ouro.cli.main import main
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.usage import UsageEntry, UsageSelection


def test_cli_can_filter_and_group_independent_plugin_usage(tmp_path, capsys):
    with SQLiteStore(tmp_path) as store:
        store.usage.record_usage(
            UsageEntry(
                "request",
                "faux",
                "faux",
                7,
                0,
                purpose="plugin",
                owner_id="dev.ouro.review",
            )
        )
        store.usage.record_usage(
            UsageEntry(
                "run_request",
                "faux",
                "faux",
                5,
                2,
                "session",
                "run",
                "session",
                cost_microusd=100000,
            )
        )
    args = ["--home", str(tmp_path), "--plugin", "dev.ouro.review", "--purpose", "plugin", "--json"]
    assert main(["usage", "summary", "--group-by", "plugin", *args]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["totals"]["request_count"] == 1 and summary["totals"]["input_tokens"] == 7
    assert summary["groups"][0]["key"] == ["dev.ouro.review"]
    assert main(["usage", "list", *args]) == 0
    assert json.loads(capsys.readouterr().out)["entries"][0]["run_id"] is None


@pytest.mark.parametrize(
    "costs,expected",
    [
        ([None], "Estimated cost (USD): -"),
        ([None, 0.2], "Estimated cost (USD): 0.20000000 (partial)"),
        ([0.0], "Estimated cost (USD): 0.00000000"),
    ],
)
def test_cli_unknown_cost_count_and_recorded_billing_modes(tmp_path, capsys, costs, expected):
    with SQLiteStore(tmp_path) as store:
        for index, cost in enumerate(costs):
            store.usage.record_usage(
                UsageEntry(
                    str(index),
                    "provider",
                    "model",
                    10,
                    4,
                    "session",
                    "run",
                    "session",
                    billing_mode="subscription" if cost is None else "usage_based",
                    cost_microusd=round(cost * 1_000_000) if cost is not None else None,
                )
            )
    args = ["--home", str(tmp_path)]
    assert main(["usage", "summary", *args]) == 0
    text = capsys.readouterr().out
    assert expected in text
    assert f"Unpriced requests: {costs.count(None)}" in text
    assert "Billing modes:" in text
    assert main(["usage", "summary", "--group-by", "billing_mode", "--json", *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["totals"]["unpriced_request_count"] == costs.count(None)
    assert {group["key"][0] for group in result["groups"]} == set(result["totals"]["billing_modes"])
    assert main(["usage", "list", *args]) == 0
    assert "billing_mode=" in capsys.readouterr().out


async def test_default_runtime_records_provider_usage_not_context_estimates(tmp_path, capsys):
    workspace = str(tmp_path.resolve())
    async with build_engine(tmp_path) as engine:
        session = await engine.sessions.create_with_input(
            SessionMeta(workspace=workspace),
            SessionUiMeta(),
            QueuedInput({"text": "A very long prompt. " * 2000}),
        )
        run = await engine.serve_one()
        assert run.status == "completed"
        assert engine.agents.usage.query_run_usage(run.run_id).input_tokens == 1
    assert main(["usage", "list", "--home", str(tmp_path), "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)["entries"]
    assert (entry["input_tokens"], entry["output_tokens"]) == (1, 4)
    assert entry["metadata"]["token_source"] == "provider_response"
    assert entry["session_id"] == session.meta.session_id
    assert entry["workspace"] == workspace


async def test_failed_compaction_still_records_billable_provider_usage(tmp_path):
    async with build_engine(tmp_path) as engine:
        session = await engine.sessions.create_with_input(
            SessionMeta(), SessionUiMeta(), QueuedInput({"text": "first turn"})
        )
        sid = session.meta.session_id
        await engine.serve_one()
        await engine.sessions.enqueue(sid, QueuedInput({"text": "second turn"}))
        await engine.serve_one()
        run, record = await engine.runs.compact(sid)
        assert run.termination_reason == "failed" and record is None
        assert "non-empty <summary>" in run.error
        report = engine.agents.usage.list_entries(UsageSelection(), 10, None)
        assert [item.entry.purpose for item in report.rows] == ["compaction", "agent", "agent"]
        assert report.rows[0].entry.input_tokens == 1
        assert report.rows[0].entry.run_kind == "compaction"
        inspected = engine.inspect_context(sid)
        assert inspected["context_status"]["provider_reported_input_tokens"] == 1
        assert inspected["provider_context"]["messages"][-1]["role"] == "user"


async def test_runtime_workspace_attribution_is_independent_of_session_state(tmp_path):
    first, second = (str((tmp_path / name).resolve()) for name in ("first", "second"))
    async with build_engine(tmp_path / "home") as engine:
        sessions = []
        for workspace in (first, second):
            session = await engine.sessions.create_with_input(
                SessionMeta(workspace=workspace),
                SessionUiMeta(),
                QueuedInput({"text": "workspace context"}),
            )
            await engine.serve_one()
            sessions.append(session)
        engine.sessions.update_meta(sessions[0].meta.session_id, {"workspace": second})
        usage = engine.agents.usage
        assert {
            key[0]: row.requests
            for key, row in usage.summarize(UsageSelection(), ("workspace",)).groups.items()
        } == {first: 1, second: 1}
        assert (
            usage.summarize(UsageSelection(matches={"workspace": (first,)}), ()).totals.requests
            == 1
        )


@pytest.mark.parametrize(
    ("since", "until", "expected"),
    [
        ("2026-07-15T00:00:00.250Z", "2026-07-15T00:00:00.500Z", ["start"]),
        ("2026-07-15T08:00:00.250+08:00", "2026-07-15T00:00:00.500", ["start"]),
        ("2026-07-15Z", "2026-07-15T00:00:00.500Z", ["start"]),
        ("2026-07-14", "2026-07-15Z", []),
        ("2026-07-15Z+08:00", "2026-07-15T00:00:00.500Z", ["start"]),
    ],
)
def test_usage_timestamps_include_start_and_exclude_end(tmp_path, capsys, since, until, expected):
    with SQLiteStore(tmp_path) as store:
        for name, micros in (("start", 250000), ("end", 500000)):
            store.usage.record_usage(
                UsageEntry(
                    name,
                    "demo",
                    "local",
                    1,
                    1,
                    "session",
                    "run",
                    "session",
                    occurred_at=datetime(2026, 7, 15, microsecond=micros, tzinfo=UTC),
                )
            )

    args = ["usage", "list", "--home", str(tmp_path), "--since", since, "--until", until, "--json"]
    assert main(args) == 0
    entries = json.loads(capsys.readouterr().out)["entries"]
    assert [entry["request_id"] for entry in entries] == expected


def test_usage_cli_filters_modifies_and_resets_entries(tmp_path, capsys) -> None:
    with SQLiteStore(tmp_path) as store:
        store.usage.record_usage(
            UsageEntry(
                "request-a",
                "provider-a",
                "model-a",
                10,
                5,
                "ses_a",
                "run_a",
                "ses_a",
                endpoint_id="endpoint-a",
                occurred_at=datetime(2026, 7, 15, 8, tzinfo=UTC),
            )
        )
        (item,) = store.usage.list_entries(UsageSelection(), 1, None).rows

    assert (
        main(
            [
                "usage",
                "summary",
                "--home",
                str(tmp_path),
                "--since",
                "2026-07-15",
                "--until",
                "2026-07-15",
                "--model",
                "model-a",
                "--group-by",
                "model",
                "--json",
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["totals"]["total_tokens"] == 15
    assert summary["groups"][0]["key"] == ["model-a"]

    assert (
        main(
            [
                "usage",
                "modify",
                item.entry_id,
                "--home",
                str(tmp_path),
                "--input-tokens",
                "12",
                "--note",
                "invoice correction",
                "--json",
            ]
        )
        == 0
    )
    modified = json.loads(capsys.readouterr().out)
    assert modified["entry"]["revision"] == 2
    assert modified["entry"]["input_tokens"] == 12

    assert (
        main(
            [
                "usage",
                "reset",
                "--home",
                str(tmp_path),
                "--provider",
                "provider-a",
                "--note",
                "new period",
                "--force",
                "--json",
            ]
        )
        == 0
    )
    reset = json.loads(capsys.readouterr().out)
    assert reset["affected_count"] == 1
    with SQLiteStore(tmp_path) as store:
        assert store.usage.list_entries(UsageSelection(), 1, None).rows == ()
        assert store.usage.query_run_usage("run_a").input_tokens == 10
        billed = store.usage.audit(10, None).rows[1].entry
        assert billed is not None and billed.entry.input_tokens == 12


def test_cli_combines_workspace_filters_groups_and_page_cursors(tmp_path, capsys):
    workspace = str((tmp_path / "project").resolve())
    with SQLiteStore(tmp_path) as store:
        for index in range(3):
            store.usage.record_usage(
                UsageEntry(
                    str(index),
                    "provider",
                    "model",
                    5,
                    2,
                    "session",
                    "run",
                    "session",
                    workspace=workspace,
                    billing_mode="usage_based",
                )
            )
    args = ["--home", str(tmp_path), "--json"]
    filters = ["--workspace", workspace, "--provider", "provider", "--billing-mode", "usage_based"]
    assert (
        main(
            [
                "usage",
                "summary",
                *args,
                *filters,
                "--group-by",
                "workspace",
                "--group-by",
                "provider",
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["group_by"] == ["workspace", "provider"]
    assert summary["groups"][0]["key"] == [workspace, "provider"]
    assert summary["totals"]["total_tokens"] == 21
    assert main(["usage", "list", *args, *filters, "--limit", "2"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert (
        main(
            [
                "usage",
                "list",
                *args,
                *filters,
                "--limit",
                "2",
                "--before",
                json.dumps(first["next_cursor"]),
            ]
        )
        == 0
    )
    last = json.loads(capsys.readouterr().out)
    assert len(first["entries"]) == 2 and len(last["entries"]) == 1
    assert not last["truncated"] and last["next_cursor"] is None
    assert main(["usage", "audit", *args, "--limit", "2"]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert main(["usage", "audit", *args, "--before", str(audit["next_cursor"])]) == 0
    assert len(json.loads(capsys.readouterr().out)["events"]) == 1


def test_interactive_usage_corrections_preserve_audit_and_require_confirmation(
    tmp_path, capsys, monkeypatch
):
    def usage(*args, ok=True):
        code = main(["usage", *args, "--home", str(tmp_path)])
        captured = capsys.readouterr()
        assert (code == 0) is ok, captured
        return captured.out + captured.err

    assert "No usage ledger events" in usage("audit")
    assert "No provider usage entries" in usage("list")
    with SQLiteStore(tmp_path) as store:
        for index in range(2):
            store.usage.record_usage(
                UsageEntry(
                    f"r{index}",
                    "demo",
                    "local",
                    3,
                    1,
                    "sid",
                    "rid",
                    "sid",
                    occurred_at=datetime(2026, 6, 2, index, tzinfo=UTC),
                )
            )
    report = usage(
        "summary", "--group-by", "model", "--since", "2026-06-02T00:00:00Z", "--until", " "
    )
    assert "model=local: 2 requests, 8 tokens" in report
    first = usage("list", "--limit", "1")
    assert "Showing 1 of 2" in first and "demo/local in=3 out=1" in first
    cursor = first.split("Next cursor: ")[1].strip()
    identity = json.loads(cursor)["entry_id"]
    second = usage("list", "--before", cursor)
    assert identity not in second and "Next cursor" not in second
    assert json.loads(usage("show", identity))["entry_id"] == identity
    assert json.loads(usage("show", identity, "--json"))["entry"]["revision"] == 1
    assert "finite" in usage(
        "modify", identity, "--note", "bad", "--estimated-cost", "nan", ok=False
    )
    assert "revision 2" in usage("modify", identity, "--note", "invoice", "--estimated-cost", "0.5")
    assert "not found" in usage("show", "unknown", ok=False)
    assert "not found" in usage(
        "modify", "unknown", "--note", "test", "--input-tokens", "3", ok=False
    )
    assert "--force" in usage("reset", "--note", "monthly", "--json", ok=False)
    replies = iter(["no", "yes"])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    assert "Cancelled" in usage("reset", "--note", "monthly")
    assert "Requests: 2" in usage("summary")
    assert "2 entries, 8 tokens" in usage("reset", "--note", "monthly")
    assert "No provider usage entries" in usage("list")
    page = usage("audit", "--limit", "1")
    assert "monthly" in page and "Next cursor" in page
    assert "invoice" in usage("audit", "--before", page.split("Next cursor: ")[1].strip())


@pytest.mark.parametrize(
    "args, reason",
    [
        (["--before", "[]"], "invalid usage page cursor"),
        (["--before", '{"entry_id":"a"}'], "requires an occurrence time"),
        (["--since", "invalid"], "invalid ISO usage date"),
        (["--until", "2026-07-15Z08:00:00"], "invalid ISO usage date"),
    ],
)
def test_usage_list_reports_invalid_filters(tmp_path, capsys, args, reason):
    assert main(["usage", "list", "--home", str(tmp_path), *args]) != 0
    captured = capsys.readouterr()
    assert reason in captured.out + captured.err

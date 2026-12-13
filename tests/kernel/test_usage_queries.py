import json

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.commands.usage import audit_usage, list_usage, reset_usage, summarize_usage
from ouro.kernel.usage import UsageEntry


def record(home, *values):
    with SQLiteStore(home) as store:
        for identity, inputs, outputs, cost in values:
            store.usage.record_usage(
                UsageEntry(
                    identity,
                    "provider",
                    "test",
                    inputs,
                    outputs,
                    cost_microusd=cost,
                    purpose="plugin",
                    owner_id="test",
                )
            )


def test_usage_totals_and_mutation_output_follow_base_counts(tmp_path, capsys):
    record(tmp_path, ("a", 10, 0, 5), ("b", 0, 5, None))
    assert summarize_usage(home=tmp_path, json_mode=True) == 0
    totals = json.loads(capsys.readouterr().out)["totals"]
    assert totals["total_tokens"] == 15
    assert totals["unpriced_request_count"] == 1
    record(tmp_path, ("c", 10, 0, None))
    assert reset_usage(home=tmp_path, force=True, note="test reset", json_mode=True) == 0
    reset = json.loads(capsys.readouterr().out)
    assert reset["affected_count"] == 3
    assert reset["affected_totals"]["total_tokens"] == 25
    assert reset["affected_totals"]["unpriced_request_count"] == 2


@pytest.mark.parametrize("audit", [False, True])
def test_pagination_output_follows_cursor_without_separate_flag(tmp_path, capsys, audit):
    record(tmp_path, ("a", 10, 0, 5), ("b", 0, 5, None))
    read = audit_usage if audit else list_usage
    assert read(home=tmp_path, limit=1, json_mode=True) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["truncated"] and first["next_cursor"] is not None
    if audit:
        assert audit_usage(home=tmp_path, limit=1, before=first["next_cursor"], json_mode=True) == 0
    else:
        assert (
            list_usage(
                home=tmp_path, limit=1, before=json.dumps(first["next_cursor"]), json_mode=True
            )
            == 0
        )
    last = json.loads(capsys.readouterr().out)
    assert not last["truncated"]
    assert last["next_cursor"] is None

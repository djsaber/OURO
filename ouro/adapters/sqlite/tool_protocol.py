"""Versioned validation at the database and portable archive boundaries."""

import json
import sqlite3
from collections import defaultdict
from typing import Any

from ouro.kernel.errors import InvalidBundleError
from ouro.kernel.message import MessageRecord
from ouro.kernel.submission import Submission
from ouro.kernel.tool import ToolCallRecord, primary_tool_wait, validate_call_facts


def _validate(status: str, raw: str | None, started: bool, error: int | None) -> None:
    interaction = json.loads(raw) if raw else None
    if not isinstance(interaction, dict) and interaction is not None:
        raise ValueError("invalid tool interaction")
    if "_host" not in (interaction or {}):
        # The legacy failure flag combines implementation and business failures.
        if status in {"completed", "failed"}:
            if error is None or status != ("failed" if error else "completed"):
                raise ValueError("legacy tool status disagrees with its outcome")
            return
    elif not interaction or not isinstance(interaction["_host"], dict):
        raise ValueError("invalid host record")
    validate_call_facts(status, interaction, started=started, observed=error is not None)


def _legacy(raw: str | None, *, checkpoint: bool = False) -> str | None:
    if not raw:
        return raw
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid legacy record")
    if checkpoint:
        for key in ("tool_protocol", "submission", "settling_batch_id", "next_index"):
            value.pop(key, None)
        if value.get("error_code") == "tool_execution_failed":
            value.pop("error_code")
    else:
        value.pop("_host", None)
        value.pop("wait_id", None)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def migrate_v7(db: sqlite3.Connection) -> None:
    try:
        for row in db.execute(
            "SELECT c.rowid,c.status,c.interaction_json,s.started_at,o.is_error "
            "FROM tool_calls c LEFT JOIN tool_starts s "
            "USING(session_id,run_id,batch_id,tool_call_id,attempt) LEFT JOIN tool_outcomes o "
            "USING(session_id,run_id,batch_id,tool_call_id,attempt)"
        ):
            raw = _legacy(row["interaction_json"])
            _validate(row["status"], raw, bool(row["started_at"]), row["is_error"])
            if raw != row["interaction_json"]:
                db.execute("UPDATE tool_calls SET interaction_json=? WHERE rowid=?", (raw, row[0]))
        for rid, checkpoint in db.execute("SELECT run_id,checkpoint_json FROM runs"):
            raw = _legacy(checkpoint, checkpoint=True)
            if raw != checkpoint:
                db.execute("UPDATE runs SET checkpoint_json=? WHERE run_id=?", (raw, rid))
    except (sqlite3.Error, ValueError) as exc:
        raise ValueError("unrecognized ouro.db format or corrupt v7 tool history") from exc


def validate_archive(tables: dict[str, list[dict[str, Any]]], version: int) -> None:
    def key(row: dict[str, Any]) -> tuple:
        return tuple(
            row[k] for k in ("session_id", "run_id", "batch_id", "tool_call_id", "attempt")
        )

    starts = {key(r) for r in tables["tool_starts"]}
    outcomes = {key(r): r["is_error"] for r in tables["tool_outcomes"]}
    calls = {key(r) for r in tables["tool_calls"]}
    if starts - calls or outcomes.keys() - calls or any(e not in (0, 1) for e in outcomes.values()):
        raise InvalidBundleError("invalid tool attempt")
    try:
        for row in tables["tool_calls"]:
            if version == 1:
                row["interaction_json"] = _legacy(row["interaction_json"])
            _validate(
                row["status"], row["interaction_json"], key(row) in starts, outcomes.get(key(row))
            )
        calls_by_run = defaultdict(list)
        messages_by_run = defaultdict(list)
        for row in tables["tool_calls"]:
            calls_by_run[row["run_id"]].append(row)
        for row in tables["messages"]:
            if row["role"] in ("assistant", "tool_result"):
                messages_by_run[row["run_id"]].append(row)
        for run in tables["runs"]:
            if version == 1:
                run["checkpoint_json"] = _legacy(run["checkpoint_json"], checkpoint=True)
            else:
                rid = run["run_id"]
                _progress(run, calls_by_run[rid], messages_by_run[rid])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise InvalidBundleError(str(exc)) from exc


def _validate_plan(plan: Submission, facts: dict[str, Any]) -> None:
    data = facts["submission"]
    cursor = facts["next_index"]
    phase = facts["phase"]
    if (
        not plan.calls
        or not all(isinstance(data[k], str) and data[k] for k in ("id", "turn_id"))
        or plan.producer not in ("model", "driver")
        or type(cursor) is not int
        or not 0 <= cursor <= len(plan.calls)
        or phase not in ("model_tools", "tools", "after_tools")
        or phase == "model_tools"
        and (cursor or plan.producer != "model")
        or (phase == "after_tools") != (cursor == len(plan.calls) or "skipped" in facts)
        or len({c.tool_call_id for c in plan.calls}) != len(plan.calls)
    ):
        raise ValueError("invalid tool progress")
    if cursor < len(plan.calls):
        plan.group(cursor)
    compact = "bindings" in data
    if compact:
        bindings = data["bindings"]
        if not isinstance(bindings, dict) or set(bindings) != {c.tool_name for c in plan.calls}:
            raise ValueError("invalid tool bindings")
        for binding in bindings.values():
            if binding is not None and (
                not isinstance(binding, dict)
                or not isinstance(binding.get("identity"), str)
                or not isinstance(binding.get("source"), str)
                or binding.get("effect") not in ("read_only", "state_changing", "unknown")
                or type(binding.get("resumable", False)) is not bool
            ):
                raise ValueError("invalid tool binding")
    seen = set()
    i = 0
    while i < len(plan.calls):
        group = plan.group(i)
        if group[0].batch_id in seen:
            raise ValueError("non-contiguous tool group")
        seen.add(group[0].batch_id)
        for call in group:
            if (
                not call.tool_call_id
                or not call.tool_name
                or not call.batch_id
                or not isinstance(call.arguments, dict)
                or not (call.binding or (call.interaction or {}).get("unavailable") is True)
            ):
                raise ValueError("invalid tool admission")
            if not compact:
                item = data["items"][i]
                host = call.host
                if (
                    item["id"] != call.tool_call_id
                    or item["batch"] != call.batch_id
                    or item["status"] not in ("ready", "failed")
                    or host.get("version") != 2
                    or host.get("submission_id") != plan.identity
                    or host.get("turn_id") != plan.turn_id
                    or host.get("single") is not (len(plan.calls) == 1)
                    or host.get("requires_parallel") is not (len(group) > 1)
                    or len(group) > 1
                    and call.status != "failed"
                    and host.get("behavior") != "parallel"
                ):
                    raise ValueError("inconsistent legacy admission")
            i += 1


def _progress(
    run: dict[str, Any], rows: list[dict[str, Any]], messages: list[dict[str, Any]]
) -> None:
    facts = json.loads(run["checkpoint_json"] or "{}") or {}
    active = run["active_batch_id"]
    if "tool_protocol" not in facts:
        if any(
            row["batch_id"] == active
            and (json.loads(row["interaction_json"] or "{}").get("_host") or {}).get(
                "submission_id"
            )
            not in (None, active)
            for row in rows
        ):
            raise ValueError("missing submission checkpoint")
        return
    if facts["tool_protocol"] != 2 or not isinstance(facts["submission"], dict):
        raise ValueError("unknown submission protocol")
    message = None
    if facts["producer"] == "model":
        source = next((m for m in messages if m["message_id"] == facts["message_id"]), None)
        if not source or source["role"] != "assistant":
            raise ValueError("missing source response")
        blocks = json.loads(source["content_json"])
        if "bindings" in facts["submission"] and any(
            not isinstance(b.get("batch_id"), str) or not b["batch_id"] or "admission" in b
            for b in blocks
            if b.get("type") == "tool_call"
        ):
            raise ValueError("missing tool group")
        message = MessageRecord(
            "assistant",
            blocks,
            message_id=source["message_id"],
            turn_id=source["turn_id"],
        )
    plan = Submission.restore(facts, message)
    _validate_plan(plan, facts)
    cursor = facts["next_index"]
    expected = plan.calls[:cursor]
    if active:
        if (
            facts["phase"] != "tools"
            or cursor >= len(plan.calls)
            or plan.calls[cursor].batch_id != active
        ):
            raise ValueError("active batch does not match submission")
        expected += plan.group(cursor)
    marker = facts.get("settling_batch_id")
    if marker is not None and marker != active:
        raise ValueError("settlement does not match active batch")
    actual = []
    batches = {c.batch_id for c in plan.calls}
    for r in rows:
        interaction = json.loads(r["interaction_json"] or "{}")
        host = interaction.get("_host", {})
        if r["batch_id"] in batches or host.get("submission_id") == plan.identity:
            actual.append(
                ToolCallRecord(
                    r["batch_id"],
                    r["tool_call_id"],
                    r["seq"],
                    r["tool_name"],
                    json.loads(r["arguments_json"]),
                    r["status"],
                    r["attempt"],
                    interaction,
                )
            )
    actual.sort(key=lambda c: c.seq)
    if len(expected) != len(actual):
        raise ValueError("tool history does not match submission")
    for i, (original, call) in enumerate(zip(expected, actual, strict=True)):
        if (
            original.seq != call.seq
            or original.tool_name != call.tool_name
            or original.key != call.key
            or original.arguments != call.host.get("original_arguments", call.arguments)
            or original.binding != call.binding
            or any(call.host.get(k) != v for k, v in original.host.items())
            or "bindings" in facts["submission"]
            and "read_only" in call.host
            or (original.interaction or {}).get("mode_activations")
            != (call.interaction or {}).get("mode_activations")
            or (original.interaction or {}).get("unavailable")
            != (call.interaction or {}).get("unavailable")
            or (i < cursor or marker)
            and call.status not in {"completed", "failed", "aborted", "unknown_outcome"}
        ):
            raise ValueError("inconsistent tool execution history")
    if run["status"] == "suspended" and run["suspend_reason"] != primary_tool_wait(
        call.status for call in actual[cursor:]
    ):
        raise ValueError("inconsistent tool wait")
    receipts = [
        (block["batch_id"], block["tool_call_id"])
        for m in sorted(messages, key=lambda m: m["seq"])
        if m["role"] == "tool_result" and m["turn_id"] == plan.turn_id
        for block in json.loads(m["content_json"])
        if block["type"] == "tool_result" and block.get("producer", "model") == plan.producer
    ]
    published = plan.calls if facts["phase"] == "after_tools" else plan.calls[:cursor]
    if receipts != [(c.batch_id, c.tool_call_id) for c in published]:
        raise ValueError("tool receipts do not match committed progress")

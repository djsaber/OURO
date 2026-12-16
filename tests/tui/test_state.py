import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import JsonValue

from ouro.config.models import AvailableModel
from ouro.kernel.run import RunRecord, RunStatus, SuspendReason
from ouro.tui.runtime.models import (
    EventRecord,
    PendingInteraction,
    RuntimeToolCallActivity,
    SessionObservationSnapshot,
    SessionView,
)
from ouro.tui.runtime.status import format_duration, project_run_presentation
from ouro.tui.runtime.stream import SessionProjection, WindowStream, question_text

START = datetime(2026, 8, 11, tzinfo=UTC)


def snapshot(
    status: RunStatus | None = "running",
    *,
    suspend_reason: SuspendReason | None = None,
    **fields: Any,
) -> SessionObservationSnapshot:
    runs = (
        (
            RunRecord(
                session_id="ses_test",
                run_id="run_test",
                status=status,
                created_at=START,
                updated_at=START,
                history_epoch=0,
                suspend_reason=suspend_reason,
            ),
        )
        if status
        else ()
    )
    session = SessionView(
        session_id="ses_test",
        root_session_id="ses_test",
        title="Session",
        title_source="user",
        created_at=START,
        updated_at=START,
        pinned=False,
        archived=False,
        active_run_id=runs[0].run_id if runs else None,
        status="running" if runs else "idle",
    )
    return SessionObservationSnapshot(session=session, runs=runs, **fields)


def _event(sequence: int, event_type: str, **payload: object) -> EventRecord:
    return EventRecord(
        session_id="ses_test",
        run_id="run_test",
        sequence=sequence,
        payload=payload,
        kind=event_type,
    )


def test_projection_without_run_is_idle() -> None:
    projection = SessionProjection(snapshot(None))

    assert projection.activity.status == "idle"
    assert projection.activity.activity == "idle"
    assert projection.activity.run_id is None


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-1, "0ms"),
        (0, "0ms"),
        (0.000001, "0ms"),
        (0.1234, "123ms"),
        (0.9994, "999ms"),
        (0.9996, "1.0s"),
        (1, "1.0s"),
        (2.54, "2.5s"),
        (59.94, "59.9s"),
        (59.96, "1m 00.0s"),
        (60, "1m 00.0s"),
        (3_425.4, "57m 05.4s"),
        (3_599.94, "59m 59.9s"),
        (3_599.96, "1h 0m 00.0s"),
        (3_600, "1h 0m 00.0s"),
        (3_661.2, "1h 1m 01.2s"),
        (86_399.94, "23h 59m 59.9s"),
        (86_399.96, "1d 0h 0m 00.0s"),
        (86_400, "1d 0h 0m 00.0s"),
        (93_784.5, "1d 2h 3m 04.5s"),
        (864_001, "10d 0h 0m 01.0s"),
    ],
)
def test_duration_carries_units_at_display_precision(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected


def test_run_presentation_preserves_failure_information() -> None:
    run = RunRecord(
        run_id="run_test",
        session_id="ses_test",
        status="terminated",
        error="provider request failed",
        created_at=START,
        updated_at=START,
        history_epoch=0,
        checkpoint={"model_id": "ecom-coder"},
        termination_reason="failed",
    )

    presentation = project_run_presentation(run)

    assert presentation.status == "failed"
    assert presentation.error == "provider request failed"


@pytest.mark.parametrize(
    ("display_name", "expected"),
    (("Friendly model", "Friendly model"), (None, "provider-model")),
)
def test_run_presentation_uses_display_name_with_model_id_fallback(
    display_name: str | None,
    expected: str,
) -> None:
    run = RunRecord(
        run_id="run_test",
        session_id="ses_test",
        status="completed",
        created_at=START,
        updated_at=START,
        history_epoch=0,
        checkpoint={"model_id": "provider-model", "endpoint_id": "internal-endpoint"},
    )
    model = AvailableModel(
        key="provider/internal-endpoint",
        provider_id="provider",
        endpoint_id="internal-endpoint",
        model_id="provider-model",
        display_name=display_name,
    )

    presentation = project_run_presentation(run, models=(model,))

    assert presentation.model == expected
    assert presentation.model != "internal-endpoint"


def test_projection_accumulates_stream_and_ignores_duplicate_events() -> None:
    projection = SessionProjection(snapshot())
    assert projection.apply(_event(1, "text_delta", text="Hello "))
    second = _event(2, "text_delta", text="**OURO**")
    assert projection.apply(second)
    assert not projection.apply(second)
    assert projection.assistant_text == "Hello **OURO**"
    assert SessionProjection(snapshot("completed")).activity.status == "completed"


def test_projection_times_reasoning_separately_from_answer_across_attachment() -> None:
    completion = START + timedelta(milliseconds=850)
    text = replace(_event(3, "text_delta", text="Done"), created_at=completion)
    projection = SessionProjection(snapshot(request_started_at=START, reasoning="Inspecting "))
    assert projection.reasoning_started_at == START
    assert projection.reasoning_duration_seconds is None
    assert projection.apply(_event(2, "reasoning_delta", text="the event path."))
    assert projection.reasoning_text == "Inspecting the event path."
    assert projection.assistant_text == ""
    assert projection.apply(text)
    assert projection.assistant_text == "Done"
    assert projection.reasoning_duration_seconds == pytest.approx(0.85)
    reopened = SessionProjection(
        snapshot(
            request_started_at=START,
            reasoning_ended_at=completion,
            reasoning="Inspecting the event path.",
            text="Done",
        )
    )
    assert reopened.reasoning_duration_seconds == pytest.approx(0.85)
    assert not projection.apply(text)
    assert reopened.assistant_text == "Done"


def test_projection_tracks_tool_lifecycle_and_parallel_approvals() -> None:
    args: dict[str, JsonValue] = {"path": "notes.md", "content": "one\ntwo"}
    calls = tuple(
        RuntimeToolCallActivity(
            run_id="run_test",
            batch_id="batch",
            id=f"call_{i}",
            name="Write",
            status="waiting_approval",
            index=i,
            arguments=args,
            requested_at=START,
        )
        for i in range(2)
    )
    pending = tuple(
        PendingInteraction("approval", "run_test", c.id, c.name, "ses_test", "batch", 1)
        for c in calls
    )
    state = snapshot(
        "suspended",
        suspend_reason="approval",
        active_tool_calls=calls,
        pending_interactions=pending,
    )
    projection = SessionProjection(state)
    assert [p.tool_call_id for p in projection.pending_interactions] == ["call_0", "call_1"]
    assert projection.pending_interaction == pending[0]
    assert projection.activity.tool_calls[0].status == "waiting_approval"
    running = replace(calls[0], status="running", started_at=START)
    after = SessionProjection(
        replace(state, active_tool_calls=(running, calls[1]), pending_interactions=pending[1:])
    )
    assert after.pending_interaction == pending[1]
    result = {"path": "notes.md", "mode": "overwrite"}
    done = replace(running, status="completed", result_data=result, ended_at=START)
    finished = SessionProjection(snapshot(active_tool_calls=(done,)))
    assert finished.pending_interaction is None
    [tool] = finished.activity.tool_calls
    assert tool.status == "completed" and tool.arguments == args and tool.result_data == result
    assert (
        tool.requested_at is not None and tool.started_at is not None and tool.ended_at is not None
    )
    assert tool.requested_at <= tool.started_at <= tool.ended_at


def test_projection_restores_a_parked_agent_call_as_waiting_child() -> None:
    call = RuntimeToolCallActivity(id="spawn", name="SpawnAgent", status="waiting_child", index=0)
    projection = SessionProjection(
        snapshot("suspended", suspend_reason="child_wait", active_tool_calls=(call,))
    )
    assert projection.activity.tool_calls[0].status == "waiting_child"
    assert projection.activity.activity == "waiting_child"


def test_projection_exposes_structured_user_question() -> None:
    prompt = "Which environment should OURO use?"
    pending = PendingInteraction(
        "question",
        "run_test",
        "ask",
        "AskUser",
        request={"question": prompt},
        session_id="ses_test",
        batch_id="batch",
        attempt=1,
    )
    projection = SessionProjection(
        snapshot("suspended", suspend_reason="user_input", pending_interactions=(pending,))
    )
    interaction = projection.pending_interaction
    assert interaction is not None and interaction.kind == "question"
    assert interaction.tool_name == "AskUser" and interaction.batch_id == "batch"
    assert question_text(interaction) == prompt


@pytest.mark.parametrize("boundary", ["session_id", "run_id", "history_epoch", "turn_id"])
def test_projection_rejects_events_outside_the_current_request(boundary) -> None:
    projection = SessionProjection(snapshot(request_id="request"))
    event = replace(_event(1, "text_delta", text="different request"), turn_id="request")
    changes: dict[str, Any] = {boundary: 2 if boundary == "history_epoch" else "other"}
    event = replace(event, **changes)
    assert not projection.apply(event)
    assert projection.assistant_text == ""


async def test_live_stream_exposes_connection_failure_and_allows_reattachment(
    window_client, tmp_path, monkeypatch
):
    client = await window_client(tmp_path)
    created = await client.request("POST", "/v1/sessions")
    sid = created["meta"]["session_id"]
    with monkeypatch.context() as patch:

        @asynccontextmanager
        async def broken(*args, **kwargs):
            raise ConnectionError("event stream interrupted")
            yield

        patch.setattr(client, "stream", broken)
        stream = WindowStream(client, sid, "conversation")
        with pytest.raises(ConnectionError, match="event stream interrupted"):
            await stream.receive()
        stream.close()
    stream = WindowStream(client, sid, "conversation")
    try:
        assert (await stream.receive())["kind"] == "snapshot"
    finally:
        stream.close()
        await asyncio.gather(stream.reader, return_exceptions=True)

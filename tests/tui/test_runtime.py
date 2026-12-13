"""Exercise window operations against the engine wire contract without a UI loop."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from threading import get_ident
from unittest.mock import AsyncMock, Mock, call

import pytest

from ouro.bootstrap import build_configuration
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import (
    SessionMeta,
    SessionModeState,
    SessionSnapshot,
    SessionState,
    SessionUiMeta,
)
from ouro.kernel.values import now
from ouro.server.client import EngineClient
from ouro.tui.runtime.client import HostClient
from ouro.tui.runtime.config_gateway import ConfigGateway
from ouro.tui.runtime.models import RUNTIME_TOOL_ARGUMENT_TAIL_MAX_CHARS
from ouro.tui.runtime.status import format_context_preview, run_display_status
from ouro.tui.runtime.stream import SessionProjection, WindowStreams


def wire(record):
    return json.loads(json.dumps(asdict(record), default=datetime.isoformat))


def detail():
    return wire(
        SessionSnapshot(
            SessionMeta(session_id="s"),
            SessionUiMeta("Session"),
            SessionState("running", "r", 2, None, None, now()),
            SessionModeState(),
        )
    )


def test_status_preserves_suspension_reason_and_pairs_tool_results():
    run = RunRecord("s", 2, status="suspended", suspend_reason="approval")
    assert run_display_status(run) == "waiting_approval"
    preview = format_context_preview(
        {
            "system_prompt": "Be concise.",
            "messages": [
                {"role": "assistant", "content": [], "tool_calls": [{"id": "1", "name": "Read"}]},
                {
                    "role": "tool_result",
                    "tool_result": {"tool_call_id": "1", "is_error": True, "tool_name": "Read"},
                },
            ],
            "tools": [],
        }
    )
    assert preview.plain.count("[Read]") == 1
    assert any(span.style == "ouro.failure" for span in preview.spans)


async def test_reader_keeps_delta_payloads_and_bounds_argument_memory():
    run = wire(RunRecord("s", 2, run_id="r", status="running", checkpoint={"model_id": "model"}))
    payload = {
        "session": detail(),
        "summary": {"message_count": 0, "recent_run_id": "r", "last_activity_at": None},
        "stream": {
            "request_id": "turn",
            "started_at": None,
            "reasoning_ended_at": None,
            "reasoning": "",
            "text": "",
            "tool_calls": [],
        },
        "inputs": [],
        "compactions": [],
        "runs": [run],
        "history": {"messages": [], "next_before_seq": None},
    }
    text = {"text": "delta"}
    delta = {"index": 0, "arguments_delta": "a" * 10000 + "z"}
    exited = asyncio.Event()

    async def events():
        yield {"kind": "snapshot", "run_id": "r", "payload": payload}
        for kind, data in [("text_delta", text), ("text_delta", text), ("tool_call_delta", delta)]:
            yield {"kind": kind, "run_id": "r", "payload": data}
        await asyncio.Event().wait()

    @asynccontextmanager
    async def stream(sid, *, view):
        assert (sid, view) == ("s", "conversation")
        try:
            yield events()
        finally:
            exited.set()

    engine = Mock(spec=EngineClient)
    engine.stream = stream
    streams = WindowStreams(engine)
    try:
        reader = await streams.observe("s")
        assert reader.initial_snapshot.runs[0].checkpoint is run["checkpoint"]
        projection = SessionProjection(reader.initial_snapshot)
        (first,) = (await anext(reader)).events
        assert first.payload is text and projection.apply(first)
        assert not projection.apply(first)
        activity = projection.activity
        assert projection.apply((await anext(reader)).events[0])
        assert projection.activity is activity
        assert projection.assistant_text == "deltadelta"
        assert projection.apply((await anext(reader)).events[0])
        (tool,) = projection.activity.tool_calls
        assert (
            tool.argument_stream_tail
            == delta["arguments_delta"][-RUNTIME_TOOL_ARGUMENT_TAIL_MAX_CHARS:]
        )
    finally:
        await streams.close()
    assert exited.is_set()
    engine.request.assert_not_called()
    engine.close.assert_called_once()


async def test_history_rejects_stale_pages_before_fetching_runs(tmp_path):
    engine = Mock(spec=EngineClient)
    host = HostClient(Mock(), home=tmp_path, client=engine)
    msg = wire(MessageRecord("assistant", [{"type": "text", "text": "answer"}], run_id="r"))
    page = {"history_epoch": 2, "messages": [msg, msg], "next_before_seq": 4}
    run = wire(RunRecord("s", 2, run_id="r", status="completed"))
    responses = {
        "/v1/sessions/s/messages?before_seq=8&limit=200": page,
        "/v1/sessions/s/runs/r": run,
        "/v1/sessions/s/summaries": [],
    }
    engine.request.side_effect = lambda method, url: responses[url]
    with pytest.raises(ConflictError):
        await host.sessions.history_window("s", before=8, history_epoch=1)
    assert engine.request.await_count == 1
    window = await host.sessions.history_window("s", before=8, history_epoch=2)
    assert window.next_before_seq == 4 and len(window.runs) == 1
    assert window.messages[0].content is msg["content"]
    assert window.messages[0].meta is msg["meta"]
    assert engine.request.await_count == 4


async def test_child_approval_uses_the_active_attempt_without_fetching_the_tree(tmp_path):
    engine = Mock(spec=EngineClient)
    host = HostClient(Mock(), home=tmp_path, client=engine)
    host.selection.session_id = "root"
    engine.request.return_value = [
        {
            "session_id": "child",
            "run_id": "r",
            "delegation_id": "d",
            "call": {
                "tool_call_id": "id/1",
                "tool_name": "Read",
                "batch_id": "batch",
                "attempt": 3,
                "status": "waiting_approval",
            },
        }
    ]
    (item,) = await host.sessions.agent_interactions()
    await host.sessions.resolve_approval(interaction=item, approved=True, reason="allowed")
    assert engine.request.await_args_list == [
        call("GET", "/v1/agents/root/interactions"),
        call(
            "POST",
            "/v1/sessions/child/interactions/id%2F1/resolve",
            run_id="r",
            batch_id="batch",
            attempt=3,
            answer={"approved": True, "reason": "allowed"},
        ),
    ]


async def test_session_status_reads_metadata_once(tmp_path):
    engine = Mock(spec=EngineClient)
    engine.request.return_value = detail()
    host = HostClient(Mock(), home=tmp_path, client=engine)
    host.selection.session_id = "s"
    _, modes, approval = await host.session_status()
    assert (modes, approval) == ((), "inherit")
    engine.request.assert_awaited_once_with("GET", "/v1/sessions/s")


async def test_local_settings_run_off_loop_and_invalidate_after_write(tmp_path: Path, monkeypatch):
    settings = build_configuration(tmp_path)
    changed = Mock()
    remote = AsyncMock()
    config = ConfigGateway(tmp_path, settings, remote, remote, lambda: None, changed)
    writer = settings.execution.update_queued_inputs
    loop_thread = get_ident()

    def write(self, **options):
        assert get_ident() != loop_thread
        return writer(**options)

    monkeypatch.setattr(type(settings.execution), "update_queued_inputs", write)
    await config.update_queued_input_consumption("all_at_once")
    assert (await config.queued_input_configuration()).consumption_mode == "all_at_once"
    changed.assert_called_once_with()
    monkeypatch.setattr(
        type(settings.execution), "update_queued_inputs", Mock(side_effect=OSError("read-only"))
    )
    with pytest.raises(OSError, match="read-only"):
        await config.update_queued_input_consumption("one_by_one")
    assert changed.call_count == 2
    remote.assert_not_called()
    await config.close()


async def test_window_constructs_local_settings_off_the_loop_at_startup(tmp_path, monkeypatch):
    from ouro.tui.runtime import config_gateway

    threads = []

    def build(home):
        threads.append(get_ident())
        return build_configuration(home)

    monkeypatch.setattr(config_gateway, "build_configuration", build)
    config = ConfigGateway(tmp_path, None, AsyncMock(), AsyncMock(), lambda: None, Mock())
    assert not threads
    try:
        await config.start()
        assert len(threads) == 1 and threads[0] != get_ident()
        assert (await config.queued_input_configuration()).consumption_mode == "one_by_one"
    finally:
        await config.close()

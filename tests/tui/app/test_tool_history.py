from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from ouro.kernel.message import MessageRecord, MessageRole
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import RuntimeToolCallActivity
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.transcript import (
    _tool_activities_from_messages,
    project_transcript_entries,
)
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import run_ready_app, screen_text, wait_for_history_render


@pytest.mark.asyncio
async def test_completed_tool_batch_archives_in_source_order(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    first = RuntimeToolCallActivity(id="call_first", name="First", status="running", index=0)
    second = RuntimeToolCallActivity(id="call_second", name="Second", status="running", index=1)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.add_user("Run both tools")
        await conversation.append_assistant("Preparing both tools.")
        await pilot.pause()
        history = conversation.query_one(ConversationHistory)

        for first_status in ("running", "completed"):
            await conversation.sync_tools((replace(first, status=first_status), second))
            await wait_for_history_render(pilot)
            await history.wait_for_refresh()

            rendered = screen_text(app)
            assert rendered.count("First") == rendered.count("Second") == 1
            assert rendered.index("Preparing both tools.") < rendered.index("First")
            assert rendered.index("First") < rendered.index("Second")

        await conversation.sync_tools(
            (
                replace(first, status="completed"),
                replace(second, status="completed"),
            )
        )
        await wait_for_history_render(pilot)
        await history.wait_for_refresh()
        tool_ids = [
            entry.tool.id
            for entry in history.entries
            if entry.kind == "tool" and entry.tool is not None
        ]
        assert tool_ids == ["call_first", "call_second"]
        rendered = screen_text(app)
        assert rendered.count("First") == rendered.count("Second") == 1
        assert rendered.index("Preparing both tools.") < rendered.index("First")
        assert rendered.index("First") < rendered.index("Second")


@pytest.mark.asyncio
async def test_history_load_renders_tool_calls_between_messages(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    tool_call_id = "tool_history_read"
    tool_started_at = datetime(2026, 8, 26, 10, 0, tzinfo=UTC)
    messages = (
        MessageRecord(
            message_id="message-1",
            created_at=datetime.now(UTC),
            role="user",
            content="Read the config",
            seq=1,
        ),
        MessageRecord(
            message_id="message-2",
            created_at=datetime.now(UTC),
            role="assistant",
            content=[
                {
                    "type": "tool_call",
                    "tool_call_id": tool_call_id,
                    "name": "read",
                    "arguments": {"path": "config.json"},
                }
            ],
            seq=2,
        ),
        MessageRecord(
            message_id="message-3",
            created_at=datetime.now(UTC),
            role="tool_result",
            seq=3,
            content=[
                {
                    "type": "tool_result",
                    "tool_call_id": tool_call_id,
                    "name": "read",
                    "is_error": False,
                    "result": {
                        "started_at": tool_started_at.isoformat(),
                        "ended_at": (tool_started_at + timedelta(seconds=3)).isoformat(),
                    },
                }
            ],
        ),
        MessageRecord(
            message_id="message-4",
            created_at=datetime.now(UTC),
            role="assistant",
            content="The config has 3 lines.",
            seq=4,
        ),
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(messages))
        await wait_for_history_render(pilot)

        history = conversation.query_one(ConversationHistory)
        tools = [entry.tool for entry in history.entries if entry.tool is not None]
        assert len(tools) == 1
        assert tools[0].id == tool_call_id
        assert tools[0].status == "completed"
        assert tools[0].started_at == tool_started_at
        assert tools[0].ended_at == tool_started_at + timedelta(seconds=3)

        rendered = history.rendered_text
        assert "read" in rendered
        assert "config.json" in rendered
        assert "3.0s" in rendered

        kinds = [entry.kind for entry in history.entries]
        assert kinds == ["user", "tool", "assistant"]


@pytest.mark.asyncio
async def test_history_load_keeps_the_active_tool_batch_in_live_rows(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    run_id = "run_active_tools"
    tool_call_id = "spawn_active"
    request = MessageRecord(
        message_id="message-1",
        created_at=datetime.now(UTC),
        run_id=run_id,
        role="assistant",
        content=[
            {
                "type": "tool_call",
                "tool_call_id": tool_call_id,
                "name": "SpawnAgent",
                "arguments": {"task": "Inspect the active child."},
            }
        ],
        seq=1,
    )
    active = RuntimeToolCallActivity(
        id=tool_call_id,
        name="SpawnAgent",
        status="waiting_child",
        index=0,
        arguments={"task": "Inspect the active child."},
        started_at=datetime.now(UTC) - timedelta(seconds=2),
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(
            project_transcript_entries(
                (request,), mutable_tool_call_keys=frozenset(((run_id, None, tool_call_id),))
            )
        )
        conversation.begin_model_request(run_id=run_id)
        await conversation.sync_tools((active,))
        await pilot.pause()

        history = conversation.query_one(ConversationHistory)
        assert not [entry for entry in history.entries if entry.tool is not None]
        row = conversation._tools[tool_call_id]
        assert row.is_attached is True
        assert row._timer is not None


def test_history_does_not_infer_tool_execution_timing_from_message_boundaries() -> None:
    started_at = datetime(2026, 8, 26, 10, 0, tzinfo=UTC)
    call_id = "untimed_call"
    request = MessageRecord(
        message_id="message-1",
        role="assistant",
        created_at=started_at,
        seq=1,
        content=[{"type": "tool_call", "tool_call_id": call_id, "name": "read", "arguments": {}}],
    )
    result = MessageRecord(
        message_id="message-2",
        role="tool_result",
        created_at=started_at + timedelta(seconds=4),
        seq=2,
        content=[
            {
                "type": "tool_result",
                "tool_call_id": call_id,
                "name": "read",
                "is_error": False,
                "result": {},
            }
        ],
    )

    activity = _tool_activities_from_messages((request, result))[(None, None, call_id)]

    assert activity.started_at is None
    assert activity.ended_at is None


@pytest.mark.parametrize(
    "second_run, second_batch", [("run", "batch_second"), ("run_second", "batch")]
)
def test_history_keeps_reused_provider_call_ids_in_their_native_scope(
    second_run: str, second_batch: str
) -> None:
    messages = []
    for index, (run_id, batch_id) in enumerate((("run", "batch"), (second_run, second_batch))):
        messages.extend(
            [
                MessageRecord(
                    message_id=f"{index}-1",
                    created_at=datetime.now(UTC),
                    run_id=run_id,
                    role="assistant",
                    turn_id=batch_id,
                    seq=index * 2 + 1,
                    content=[
                        {
                            "type": "tool_call",
                            "tool_call_id": "reused",
                            "name": "Read",
                            "arguments": {"n": index},
                        }
                    ],
                ),
                MessageRecord(
                    message_id=f"{index}-2",
                    created_at=datetime.now(UTC),
                    run_id=run_id,
                    role="tool_result",
                    turn_id=batch_id,
                    seq=index * 2 + 2,
                    content=[
                        {
                            "type": "tool_result",
                            "tool_call_id": "reused",
                            "name": "Read",
                            "is_error": bool(index),
                            "result": {},
                        }
                    ],
                ),
            ]
        )
    entries = project_transcript_entries(
        tuple(messages),
        (),
        (),
        mutable_tool_call_keys=frozenset(),
    )
    tools = [entry.tool for entry in entries if entry.tool is not None]
    assert [(tool.batch_id, tool.arguments, tool.status) for tool in tools] == [
        ("batch", {"n": 0}, "completed"),
        (second_batch, {"n": 1}, "failed"),
    ]
    selected = project_transcript_entries(
        tuple(messages),
        (),
        (),
        mutable_tool_call_keys=frozenset({(second_run, second_batch, "reused")}),
    )
    assert [entry.tool for entry in selected if entry.tool is not None] == [tools[0]]


@pytest.mark.asyncio
async def test_history_load_projects_harness_visibility_from_message_record(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    messages = tuple(
        MessageRecord(
            message_id=f"entry-{i}",
            created_at=datetime.now(UTC),
            role=cast(MessageRole, role),
            content=text,
            seq=i,
            meta={"semantic_tag": tag},
        )
        for i, (role, text, tag) in enumerate(
            (
                ("harness", "internal goal instruction", "goal-create"),
                ("user", "Ship the visible objective", None),
                ("harness", "internal assistant harness", None),
                ("assistant", "Visible answer", None),
            ),
            1,
        )
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(messages))

        entries = conversation.query_one(ConversationHistory).entries
        assert [(entry.kind, entry.text) for entry in entries] == [
            ("user", "Ship the visible objective"),
            ("assistant", "Visible answer"),
        ]


@pytest.mark.asyncio
async def test_history_load_marks_failed_tool_calls(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    tool_call_id = "tool_history_fail"
    messages = (
        MessageRecord(
            message_id="message-1",
            created_at=datetime.now(UTC),
            role="assistant",
            content=[
                {
                    "type": "tool_call",
                    "tool_call_id": tool_call_id,
                    "name": "write",
                    "arguments": {"path": "/readonly/x"},
                }
            ],
            seq=1,
        ),
        MessageRecord(
            message_id="message-2",
            created_at=datetime.now(UTC),
            role="tool_result",
            seq=2,
            content=[
                {
                    "type": "tool_result",
                    "tool_call_id": tool_call_id,
                    "name": "write",
                    "is_error": True,
                    "result": {},
                }
            ],
        ),
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(messages))
        await wait_for_history_render(pilot)

        history = conversation.query_one(ConversationHistory)
        tools = [entry.tool for entry in history.entries if entry.tool is not None]
        assert len(tools) == 1
        assert tools[0].status == "failed"
        assert "failed" not in history.rendered_text

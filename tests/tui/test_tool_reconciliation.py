import asyncio
from dataclasses import replace

import pytest

from ouro.adapters.sqlite.ledger import SessionLedger
from ouro.kernel.message import MessageRecord
from ouro.kernel.values import now
from ouro.providers import FauxProvider
from ouro.serialization.input import InputContent
from ouro.serialization.messages import ToolCallRequest
from ouro.serialization.provider import ProviderStreamEvent
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import RuntimeToolCallActivity
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import release_on_exit, run_ready_app, wait_for_history_render, wait_until


async def test_tool_preparation_failure_reconciles_live_layout(
    window_client, tmp_path, monkeypatch
):
    provider = FauxProvider()
    release = asyncio.Event()

    async def stream(**kwargs):
        yield ProviderStreamEvent.from_tool_call(ToolCallRequest(id="call_read", name="Read"))
        await release.wait()
        yield ProviderStreamEvent(type="done")

    monkeypatch.setattr(provider, "stream", stream)
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=provider))

    def fail_preparation(self, *args, **kwargs):
        raise ValueError("Tool preparation failed")

    monkeypatch.setattr(SessionLedger, "commit_tool_batch", fail_preparation)
    async with run_ready_app(app, size=(100, 30)) as pilot, release_on_exit(release):
        app.workspace.inputs.submit_run(InputContent(text="Read the workspace"), "follow_up")
        conversation = app.query_one(ConversationView)
        await wait_until(
            lambda: bool(conversation.query(".tool-row")),
            pilot,
            description="live tool preparation",
        )
        rows = tuple(conversation.query(".tool-row"))
        history = app.query_one(ConversationHistory)
        release.set()
        for worker in tuple(app.workers):
            if worker.group == "run":
                await worker.wait()
        await wait_until(
            lambda: any(entry.run and entry.run.status == "failed" for entry in history.entries),
            pilot,
            description="failed run summary",
        )
        await wait_for_history_render(pilot)
        assert not conversation.query(".tool-row")
        assert not conversation._tools
        assert all(row._timer is None for row in rows)
        live = history.entries
        live_text = history.rendered_text
        await app.workspace.sessions.open_session(app.client.selection.session_id)
        await wait_for_history_render(pilot)
        assert history.entries == live
        assert history.rendered_text == live_text


async def test_tool_snapshot_retires_missing_rows_without_rebuilding_history(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    async with run_ready_app(app) as pilot:
        conversation = app.query_one(ConversationView)
        conversation.begin_model_request(run_id="run")
        await conversation.add_user("Inspect two tools")
        await wait_for_history_render(pilot)
        history = app.query_one(ConversationHistory)
        entries = history.entries
        previews = tuple(
            RuntimeToolCallActivity(
                id=f"stream:turn:{index}", name=f"Tool{index}", index=index, status="streaming"
            )
            for index in range(2)
        )
        await conversation.sync_tools(previews)
        first, second = conversation.query(".tool-row")

        def unexpected_render(*args, **kwargs):
            raise AssertionError("preview removal must not render history")

        monkeypatch.setattr(history.renderer, "schedule", unexpected_render)
        await conversation.sync_tools(previews[:1])
        assert tuple(conversation.query(".tool-row")) == (first,)
        assert second._timer is None
        await conversation.sync_tools(())
        await conversation.sync_tools(())
        assert not conversation.query(".tool-row")
        assert first._timer is None
        assert history.entries == entries


async def test_tool_results_update_one_call_and_preserve_the_live_batch(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    async with run_ready_app(app):
        conversation = app.query_one(ConversationView)
        conversation.begin_model_request(run_id="run")
        calls = tuple(
            RuntimeToolCallActivity(
                id=f"call_{index}", name=f"Tool{index}", status="running", index=index
            )
            for index in range(2)
        )
        await conversation.sync_tools(calls)
        rows = tuple(conversation.query(".tool-row"))
        history = app.query_one(ConversationHistory)

        def result(index):
            return MessageRecord(
                message_id=f"result-{index}",
                created_at=now(),
                run_id="run",
                role="tool_result",
                seq=index + 1,
                content=[
                    {
                        "type": "tool_result",
                        "tool_call_id": f"call_{index}",
                        "name": f"Tool{index}",
                        "is_error": False,
                        "result": {},
                    }
                ],
            )

        await conversation.apply_tool_result(result(1))
        assert tuple(conversation.query(".tool-row")) == rows
        assert [row.tool.status for row in rows] == ["running", "completed"]
        assert not history.entries
        await conversation.apply_tool_result(result(0))
        assert not conversation.query(".tool-row")
        assert [entry.tool.id for entry in history.entries] == ["call_0", "call_1"]

        conversation.begin_model_request(run_id="next_run")
        await conversation.sync_tools((calls[0],))
        row = conversation.query_one(".tool-row")
        await conversation.apply_tool_result(result(0))
        assert conversation.query_one(".tool-row") is row
        assert row.run_id == "next_run" and row.tool.status == "running"


@pytest.mark.parametrize("change_scope", ["run", "batch"])
async def test_tool_snapshot_reuses_call_ids_only_within_their_scope(
    window_client, tmp_path, change_scope
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    async with run_ready_app(app):
        conversation = app.query_one(ConversationView)
        conversation.begin_model_request(run_id="run")
        call = RuntimeToolCallActivity(
            id="reused", name="Read", batch_id="batch", status="ready", index=0
        )
        await conversation.sync_tools((call,))
        old_row = conversation.query_one(".tool-row")
        if change_scope == "run":
            conversation.begin_model_request(run_id="next_run")
        else:
            call = replace(call, batch_id="next_batch")
        await conversation.sync_tools((call,))
        new_row = conversation.query_one(".tool-row")
        assert new_row is not old_row
        assert old_row._timer is None
        history = app.query_one(ConversationHistory)
        assert len(history.entries) == 1
        assert history.entries[0].run_id == "run"
        assert history.entries[0].tool.batch_id == "batch"
        assert history.entries[0].tool.status == "unknown_outcome"

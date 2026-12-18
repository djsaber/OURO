"""Regression tests for shared stream collection and ProviderUsage conversion."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Literal

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.app.context.summary import CompactionSettings, summarize
from ouro.app.plugins.generation import generate
from ouro.app.settings import Settings
from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.ports.provider import ProviderUsage, StreamChunk, model_identity
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.usage import UsageSelection

from .support import Host, Snapshot


class StreamProvider:
    def __init__(self, chunks, *, close_failure=None):
        self.chunks = chunks
        self.close_failure = close_failure
        self.closing = asyncio.Event()

    async def stream(self, request: PreparedRequest) -> AsyncIterator[StreamChunk]:
        try:
            for chunk in self.chunks:
                yield chunk
        finally:
            self.closing.set()
            if self.close_failure == "error":
                raise RuntimeError("stream close failed")
            if self.close_failure == "cancel":
                await asyncio.Event().wait()


async def _expect_close_failure(provider, operation):
    task = asyncio.create_task(operation)
    if provider.close_failure == "cancel":
        await asyncio.wait_for(provider.closing.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="stream close failed"):
            await task
    assert provider.closing.is_set()


def test_provider_usage_for_session_and_plugin_share_metering_fields() -> None:
    usage = ProviderUsage(
        input_tokens=100,
        output_tokens=25,
        cache_read_tokens=40,
        cache_write_tokens=10,
        cost_microusd=750,
        billing_mode="usage_based",
    )
    meta = SessionMeta("ses_1", "primary", "ses_1", workspace="/work")
    run = RunRecord("ses_1", 0, run_id="run_1")
    header = ModelRequestHeader("req_1", "fallback/route")
    identity = model_identity(
        {"provider_id": "openai", "endpoint_id": "ep_main", "model_id": "gpt-test"}
    )

    session_entry = usage.for_session(header, meta, run, "compaction", identity)
    assert session_entry.provider == "openai"
    assert session_entry.endpoint_id == "ep_main"
    assert session_entry.model == "gpt-test"
    assert session_entry.session_id == "ses_1"
    assert session_entry.run_id == "run_1"
    assert session_entry.root_session_id == "ses_1"
    assert session_entry.purpose == "compaction"
    assert session_entry.run_kind == "agent"
    assert session_entry.workspace == "/work"
    assert session_entry.owner_id is None
    plugin_entry = usage.for_plugin(header, "dev.ouro.ext", model_identity({}))
    assert plugin_entry.provider == "fallback/route"
    assert plugin_entry.model == "fallback/route"
    assert plugin_entry.endpoint_id is None
    assert plugin_entry.purpose == "plugin"
    assert plugin_entry.owner_id == "dev.ouro.ext"
    assert plugin_entry.session_id is None
    assert plugin_entry.run_id is None
    assert plugin_entry.root_session_id is None
    assert plugin_entry.run_kind is None
    for entry in (session_entry, plugin_entry):
        assert entry.request_id == header.request_id
        assert entry.input_tokens == usage.input_tokens
        assert entry.output_tokens == usage.output_tokens
        assert entry.cache_read_tokens == usage.cache_read_tokens
        assert entry.cache_write_tokens == usage.cache_write_tokens
        assert entry.cost_microusd == usage.cost_microusd
        assert entry.billing_mode == usage.billing_mode


@pytest.mark.parametrize("close_failure", ["error", "cancel"])
async def test_compaction_summary_persists_usage_when_stream_close_fails_or_cancels(
    tmp_path, close_failure: Literal["error", "cancel"]
) -> None:
    reported = ProviderUsage(
        input_tokens=120,
        output_tokens=45,
        cache_read_tokens=10,
        cost_microusd=500,
        billing_mode="usage_based",
    )
    stream = StreamProvider(
        (
            StreamChunk("text_delta", "<summary>Kept facts</summary>"),
            StreamChunk(
                "done",
                detail={
                    "finish_reason": "stop",
                    "provider": "openai",
                    "endpoint": "ep_main",
                    "model": "gpt-test",
                },
                usage=reported,
            ),
        ),
        close_failure=close_failure,
    )
    host = Host(stream)
    snapshot = Snapshot(host)

    with SQLiteStore(tmp_path) as store:
        meta = store.ledger.create_session(SessionMeta(), SessionUiMeta("compact")).meta
        msg = MessageRecord("user", "earlier context")
        run = store.ledger.start_run(
            meta.session_id, RunRecord(meta.session_id, 0), consumed_input_ids=(), messages=(msg,)
        )
        request = PreparedRequest(
            ModelRequestHeader("orig", "openai/ep_main", {"session_id": meta.session_id}),
            "sys",
            (AtomicFrame((msg,)),),
        )
        await _expect_close_failure(
            stream,
            summarize(
                snapshot,
                request,
                meta,
                run,
                store.ledger,
                (msg,),
                CompactionSettings(),
            ),
        )
        totals = store.usage.query_run_usage(run.run_id)
        assert totals.requests == 1
        assert totals.input_tokens == 120
        assert totals.output_tokens == 45
        assert totals.cache_read_tokens == 10
        assert totals.cost_microusd == 500
        latest = store.query.get_latest_request(meta.session_id)
        assert latest is not None and latest.settlement is not None
        assert latest.header.usage is not None
        assert latest.header.usage.input_tokens == 120


@pytest.mark.parametrize("close_failure", ["error", "cancel"])
async def test_plugin_generation_persists_usage_when_stream_close_fails_or_cancels(
    tmp_path, close_failure: Literal["error", "cancel"]
) -> None:
    reported = ProviderUsage(
        input_tokens=30,
        output_tokens=12,
        cache_write_tokens=4,
        cost_microusd=200,
        billing_mode="usage_based",
    )
    stream = StreamProvider(
        (
            StreamChunk("text_delta", "Generated output"),
            StreamChunk(
                "done",
                detail={
                    "finish_reason": "stop",
                    "provider": "openai",
                    "endpoint": "ep_plugin",
                    "model": "gpt-plugin",
                },
                usage=reported,
            ),
        ),
        close_failure=close_failure,
    )
    host = Host(stream)
    snapshot = Snapshot(host)

    with SQLiteStore(tmp_path) as store:
        await _expect_close_failure(
            stream, generate(snapshot, store.usage, "ext.demo", "openai/ep_plugin", "sys", "hello")
        )
        page = store.usage.list_entries(UsageSelection(matches={"purpose": ("plugin",)}), 10, None)
        assert len(page.rows) == 1
        entry = page.rows[0].entry
        assert entry.owner_id == "ext.demo"
        assert entry.run_id is None
        assert entry.provider == "openai"
        assert entry.endpoint_id == "ep_plugin"
        assert entry.model == "gpt-plugin"
        assert entry.input_tokens == 30
        assert entry.output_tokens == 12
        assert entry.cache_write_tokens == 4
        assert entry.cost_microusd == 200


async def test_compaction_summary_reports_reasoning_only_and_hides_error_detail(tmp_path) -> None:
    with SQLiteStore(tmp_path) as store:
        meta = store.ledger.create_session(SessionMeta(), SessionUiMeta("compact")).meta
        msg = MessageRecord("user", "earlier context")
        run = store.ledger.start_run(
            meta.session_id, RunRecord(meta.session_id, 0), consumed_input_ids=(), messages=(msg,)
        )
        request = PreparedRequest(
            ModelRequestHeader("orig", "openai/ep", {"session_id": meta.session_id}),
            "sys",
            (AtomicFrame((msg,)),),
        )

        reasoning_stream = StreamProvider(
            (
                StreamChunk("reasoning_delta", "internal thought"),
                StreamChunk("done", detail={"finish_reason": "stop"}),
            )
        )
        with pytest.raises(ValueError, match="reasoning without a final answer"):
            await summarize(
                Snapshot(Host(reasoning_stream)),
                request,
                meta,
                run,
                store.ledger,
                (msg,),
                CompactionSettings(),
            )
        assert reasoning_stream.closing.is_set()

        error_stream = StreamProvider(
            (
                StreamChunk(
                    "error",
                    "",
                    detail={"provider": "internal-secret", "endpoint": "private-ep"},
                ),
            )
        )
        with pytest.raises(ValueError, match="^provider stream failed$") as failure:
            await summarize(
                Snapshot(Host(error_stream)),
                request,
                meta,
                run,
                store.ledger,
                (msg,),
                CompactionSettings(),
            )
        assert "internal-secret" not in str(failure.value)
        assert "private-ep" not in str(failure.value)
        assert error_stream.closing.is_set()


async def test_check_provider_preserves_completion_rules_and_hides_error_detail() -> None:
    for chunks, expected in (
        (
            (
                StreamChunk("reasoning_delta", "thought"),
                StreamChunk("done", detail={"finish_reason": "stop"}),
            ),
            {"ok": True, "message": "ok"},
        ),
        (
            (StreamChunk("done", detail={"finish_reason": "length"}),),
            {"ok": True, "message": "ok"},
        ),
        (
            (
                StreamChunk(
                    "error",
                    "",
                    detail={"error_code": "rate_limited", "provider": "internal-secret"},
                ),
            ),
            {"ok": False, "message": "provider stream failed", "error_code": "rate_limited"},
        ),
    ):
        stream = StreamProvider(chunks)
        host = Host(stream)
        settings = Settings(
            store=None,  # type: ignore[arg-type]
            query=None,  # type: ignore[arg-type]
            host=host,  # type: ignore[arg-type]
            workspace_skills=lambda _workspace, skills: skills,
            invocation_route=lambda route, _options, _prompt: route,
            mcp=None,  # type: ignore[arg-type]
        )
        result = await settings.check_provider("openai/ep", {})
        assert result == expected
        assert "internal-secret" not in str(result)
        assert stream.closing.is_set()
        assert host.leases == 0

"""Regression tests for shared stream collection and ProviderUsage conversion."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Literal

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.app.context.media import MediaProjection
from ouro.app.context.summary import CompactionSettings, summarize
from ouro.app.plugins.generation import generate
from ouro.app.settings import Settings
from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.ports.provider import (
    ProviderCompletion,
    ProviderStreamEvent,
    ProviderUsage,
)
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.usage import UsageSelection
from tests.app.support import ModelStub

from .support import Host, Snapshot


class StreamProvider(ModelStub):
    def __init__(self, chunks, *, close_failure=None):
        self.chunks = chunks
        self.close_failure = close_failure
        self.closing = asyncio.Event()

    async def stream(self, request: PreparedRequest) -> AsyncIterator[ProviderStreamEvent]:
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
            ProviderStreamEvent("text_delta", text="<summary>Kept facts</summary>"),
            ProviderStreamEvent(
                "done",
                completion=ProviderCompletion(
                    finish_reason="stop", provider="openai", endpoint="ep_main", model="gpt-test"
                ),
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
                MediaProjection(store.resources),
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
            ProviderStreamEvent("text_delta", text="Generated output"),
            ProviderStreamEvent(
                "done",
                completion=ProviderCompletion(
                    finish_reason="stop",
                    provider="openai",
                    endpoint="ep_plugin",
                    model="gpt-plugin",
                ),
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
                ProviderStreamEvent("reasoning_delta", reasoning_content="internal thought"),
                ProviderStreamEvent("done", completion=ProviderCompletion(finish_reason="stop")),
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
                MediaProjection(store.resources),
            )
        assert reasoning_stream.closing.is_set()

        error_stream = StreamProvider((ProviderStreamEvent("error", error=""),))
        with pytest.raises(ValueError, match="^provider stream failed$") as failure:
            await summarize(
                Snapshot(Host(error_stream)),
                request,
                meta,
                run,
                store.ledger,
                (msg,),
                CompactionSettings(),
                MediaProjection(store.resources),
            )
        assert "internal-secret" not in str(failure.value)
        assert "private-ep" not in str(failure.value)
        assert error_stream.closing.is_set()


async def test_check_provider_preserves_completion_rules_and_hides_error_detail() -> None:
    for chunks, expected in (
        (
            (
                ProviderStreamEvent("reasoning_delta", reasoning_content="thought"),
                ProviderStreamEvent("done", completion=ProviderCompletion(finish_reason="stop")),
            ),
            {"ok": True, "message": "ok"},
        ),
        (
            (ProviderStreamEvent("done", completion=ProviderCompletion(finish_reason="length")),),
            {"ok": True, "message": "ok"},
        ),
        (
            (ProviderStreamEvent("error", error="", error_code="rate_limited"),),
            {"ok": False, "message": "provider stream failed", "error_code": "rate_limited"},
        ),
    ):
        stream = StreamProvider(chunks)
        host = Host(stream)
        settings = Settings(
            store=None,  # type: ignore[arg-type]
            query=None,  # type: ignore[arg-type]
            capabilities=host.snapshot,  # type: ignore[arg-type]
            tool_policies=lambda tools: (),
            skill_control=None,  # type: ignore[arg-type]
            invocation_route=lambda route, _options, _prompt: route,
            mcp=None,  # type: ignore[arg-type]
        )
        result = await settings.check_provider("openai/ep", {})
        assert result == expected
        assert "internal-secret" not in str(result)
        assert stream.closing.is_set()
        assert host.leases == 0

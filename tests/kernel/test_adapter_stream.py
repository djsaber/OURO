import asyncio
from contextlib import aclosing

import pytest

from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.providers import FauxProvider
from ouro.providers.engine import EngineProvider
from ouro.serialization.provider import (
    ModelMetadata,
    ProviderStreamEvent,
    RuntimeAdapter,
    ToolCallDelta,
)


def response(provider):
    adapter = RuntimeAdapter(provider, ModelMetadata(model_id="test", provider_id="test"))
    return EngineProvider(adapter).stream(
        PreparedRequest(ModelRequestHeader("request", "route"), "", ())
    )


async def test_first_plain_delta_is_visible_before_the_next_delta_and_close_releases_source():
    release, closed = asyncio.Event(), asyncio.Event()

    class Open(FauxProvider):
        async def stream(self, **kwargs):
            try:
                yield ProviderStreamEvent(type="text_delta", text="first")
                await release.wait()
                yield ProviderStreamEvent(type="text_delta", text="second")
            finally:
                closed.set()

    async with aclosing(response(Open())) as stream:
        assert (await asyncio.wait_for(anext(stream), 5)).text == "first"
        assert not release.is_set()
    assert closed.is_set()


async def test_structural_events_remain_ordered_under_consumer_backpressure():
    delivered = []

    class Burst(FauxProvider):
        async def stream(self, **kwargs):
            for i in range(200):
                delivered.append(i)
                yield ProviderStreamEvent(
                    type="tool_call_delta",
                    tool_call_delta=ToolCallDelta(index=i, arguments_delta=str(i)),
                )
            yield ProviderStreamEvent(type="reasoning_delta", reasoning_content="think")
            yield ProviderStreamEvent(type="text_delta", text="reply")
            yield ProviderStreamEvent(type="done")

    async with aclosing(response(Burst())) as stream:
        first = await anext(stream)
        await asyncio.sleep(0)
        assert delivered == [0]
        all_chunks = [first, *[chunk async for chunk in stream]]
    assert [(c.detail["index"], c.detail["arguments_delta"]) for c in all_chunks[:-3]] == [
        (i, str(i)) for i in range(200)
    ]
    assert [(c.kind, c.text) for c in all_chunks[-3:]] == [
        ("reasoning_delta", "think"),
        ("text_delta", "reply"),
        ("done", ""),
    ]


async def test_reader_exception_follows_the_preceding_event():
    error = RuntimeError("transport failed")

    class Failure(FauxProvider):
        async def stream(self, **kwargs):
            yield ProviderStreamEvent(type="text_delta", text="before")
            raise error

    async with aclosing(response(Failure())) as stream:
        assert (await anext(stream)).text == "before"
        with pytest.raises(RuntimeError) as raised:
            await anext(stream)
        assert raised.value is error


async def test_consumer_task_cancellation_closes_provider_iterator():
    started, closed = asyncio.Event(), asyncio.Event()

    class Blocked(FauxProvider):
        async def stream(self, **kwargs):
            try:
                started.set()
                await asyncio.Event().wait()
                yield ProviderStreamEvent(type="done")
            finally:
                closed.set()

    async with aclosing(response(Blocked())) as stream:
        reading = asyncio.create_task(anext(stream))
        await asyncio.wait_for(started.wait(), 5)
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        assert closed.is_set()

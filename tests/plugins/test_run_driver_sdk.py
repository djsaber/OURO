import asyncio

import pytest

from ouro.adapters.plugins.host import drive
from ouro.kernel.driver import DriverFinished, DriverResponse
from ouro.sdk import plugins as sdk


async def test_driver_context_is_scoped_to_each_invocation_and_expires_on_return():
    contexts = []
    calls = []

    class Context:
        def __init__(self, identity):
            self.identity = identity

        async def request_model(self, *, prompt="", tools=None):
            calls.append((self.identity, prompt, tools))
            return DriverResponse(self.identity, "ok", ())

    async def driver(context, resume):
        if contexts:
            with pytest.raises(RuntimeError, match="invocation has ended"):
                await contexts[0].request_model()
        contexts.append(context)
        reply = await context.request_model(prompt="Read.", tools=())
        return sdk.Finished(reply.text, reply.response_id)

    assert await drive(driver, Context("parent"), None) == DriverFinished("ok", "parent")
    assert await drive(driver, Context("child"), None) == DriverFinished("ok", "child")
    assert calls == [("parent", "Read.", ()), ("child", "Read.", ())]
    for ctx in contexts:
        with pytest.raises(RuntimeError):
            await ctx.execute_model_tools("child", checkpoint=None)
        with pytest.raises(RuntimeError):
            await ctx.execute_tools((), checkpoint=None)


async def test_cancellation_releases_the_driver_context_before_a_delayed_callback():
    ready, released = asyncio.Event(), asyncio.Event()
    saved = []

    async def driver(context, resume):
        saved.append(context)
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    task = asyncio.create_task(drive(driver, object(), None))
    await asyncio.wait_for(ready.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released.is_set()
    with pytest.raises(RuntimeError, match="invocation has ended"):
        await saved[0].request_model()

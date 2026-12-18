import asyncio
import inspect
from collections.abc import Callable
from functools import partial
from typing import Any


async def settle_owned_tasks(*tasks: asyncio.Future[Any]) -> bool:
    """Wait for owned tasks to finish despite repeated owner cancellation.

    The return value reports whether another cancellation reached the owner
    while it was settling the supplied tasks.
    """

    pending = set(tasks)
    owner_cancelled = False
    while pending:
        try:
            _, pending = await asyncio.wait(pending)
        except asyncio.CancelledError:
            owner_cancelled = True
    return owner_cancelled


async def invoke_owned_callback(
    handler: Callable[..., Any],
    *args: Any,
    on_cancel: Callable[[], None] | None = None,
    **kwargs: Any,
) -> Any:
    """Own callback completion and revoke scoped access before cancellation settles."""

    callback = partial(handler, *args, **kwargs)
    if inspect.iscoroutinefunction(handler):
        result = callback()
    else:
        result = await _await_owned(
            asyncio.create_task(asyncio.to_thread(callback)),
            cancel_task=False,
            on_cancel=on_cancel,
        )
    if inspect.isawaitable(result):

        async def await_result() -> Any:
            return await result

        return await _await_owned(
            asyncio.create_task(await_result()), cancel_task=True, on_cancel=on_cancel
        )
    return result


async def run_blocking[ResultT](
    operation: Callable[..., ResultT],
    *args: Any,
    **kwargs: Any,
) -> ResultT:
    """Run one complete synchronous operation outside the event loop.

    Cancellation does not abandon the owned thread while it may still hold a
    persistence lock or mutate durable state. The caller regains cancellation
    only after the operation has settled.
    """

    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await settle_owned_tasks(task)
        if not task.cancelled():
            task.exception()
        raise


async def _await_owned(
    task: asyncio.Task[Any], *, cancel_task: bool, on_cancel: Callable[[], None] | None
) -> Any:
    try:
        await asyncio.wait((task,))
        return task.result()
    except asyncio.CancelledError:
        if on_cancel is not None:
            on_cancel()
        if cancel_task:
            task.cancel()
        await settle_owned_tasks(task)
        if not task.cancelled() and task.exception() is None:
            # A synchronous handler may return a coroutine after cancellation.
            result = task.result()
            if inspect.iscoroutine(result):
                result.close()
        raise


__all__ = [
    "invoke_owned_callback",
    "run_blocking",
]

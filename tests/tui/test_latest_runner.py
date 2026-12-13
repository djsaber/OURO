import asyncio

import pytest

from ouro.tui.runtime.state import LatestRunner


@pytest.mark.parametrize("stale_failure", [False, True])
async def test_bursts_share_one_load_and_rerun_only_for_the_latest_value(
    stale_failure: bool,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    loads: list[int] = []
    applied: list[int] = []
    value = 0

    async def load() -> int:
        snapshot = value
        loads.append(snapshot)
        if len(loads) == 1:
            started.set()
            await release.wait()
            if stale_failure:
                raise ValueError("stale")
        return snapshot

    runner = LatestRunner(load, applied.append)
    task = runner.request()
    assert task is not None
    value = 1
    assert runner.request() is task
    await started.wait()
    for next_value in range(2, 10):
        value = next_value
        assert runner.request() is task
    release.set()
    await task
    assert loads == [1, 9]
    assert applied == [9]


async def test_current_failure_reaches_the_caller_and_allows_retry() -> None:
    applied: list[str] = []
    ready = False

    async def load() -> str:
        if not ready:
            raise ValueError("unavailable")
        return "ready"

    runner = LatestRunner(load, applied.append)
    task = runner.request()
    assert task is not None
    with pytest.raises(ValueError, match="unavailable"):
        await task
    ready = True
    retry = runner.request()
    assert retry is not None
    await retry
    assert applied == ["ready"]


async def test_close_drains_cancellation_and_discards_late_results_and_pending_work() -> None:
    started, released = asyncio.Event(), asyncio.Event()
    applied: list[str] = []

    async def load() -> str:
        assert not started.is_set()
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            released.set()
        return "late"

    runner = LatestRunner(load, applied.append)
    task = runner.request()
    await started.wait()
    runner.request()
    await runner.close()
    assert released.is_set()
    assert task is not None and task.result() is None
    assert applied == []
    assert runner.request() is None
    await runner.close()


async def test_close_before_dispatch_prevents_the_first_load() -> None:
    started = asyncio.Event()

    async def load() -> None:
        started.set()

    runner = LatestRunner(load, lambda _: None)
    task = runner.request()
    await runner.close()
    assert task is not None and task.cancelled()
    assert not started.is_set()


async def test_new_intent_after_cancel_waits_for_resource_release() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    steps: list[str] = []

    async def load() -> str:
        if started.is_set():
            steps.append("reopen")
            return "new"
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()
            steps.append("closed")
        return "abandoned"

    runner = LatestRunner(load, steps.append)
    runner.request()
    await started.wait()
    runner.cancel()
    runner.request()
    release.set()
    await runner.wait()
    assert steps == ["closed", "reopen", "new"]
    await runner.close()

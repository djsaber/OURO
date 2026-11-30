"""Settle one Run boundary before the Session can advance."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from ouro.core.callbacks import run_blocking
from ouro.core.observers import RunFinishedObservation, RunOutcomeView
from ouro.core.results import RunResult
from ouro.core.state import ACTIVE_RUN_STATUSES, RunRecord

if TYPE_CHECKING:
    from ouro.application.runs.continuations import RunContinuationSettlement
    from ouro.application.runs.lifecycle import RunLifecycle
    from ouro.application.runtime.extensions import RuntimeHostBindings


@dataclass(kw_only=True)
class RunCompletion:
    runs: RunLifecycle
    host: RuntimeHostBindings
    settle_continuation: Callable[[RunRecord, str], Awaitable[RunContinuationSettlement]]
    advance_session: Callable[[str, int], Awaitable[None]]
    release_resources: Callable[[str], None]

    async def finish(
        self,
        result: RunResult,
    ) -> RunResult:
        run = result.run
        usage = await run_blocking(self.runs.usage_for_run, run)
        try:
            if run.status not in ACTIVE_RUN_STATUSES:
                if self.host.agents is not None:
                    await self.host.agents.settle_terminal_run(run)
                settlement = await self.settle_continuation(run, result.final_text)
                run = settlement.run
                if settlement.settled:
                    await self.runs.events.publish_committed(settlement.events)
                outcome = RunOutcomeView(
                    session_id=run.session_id,
                    run_id=run.run_id,
                    status=run.status,
                    origin=run.origin,
                    final_text=result.final_text,
                    error=run.error,
                    usage=MappingProxyType(usage or {}),
                )
                await self.runs.events.observe(
                    RunFinishedObservation(
                        session_id=run.session_id,
                        run_id=run.run_id,
                        outcome=outcome,
                    )
                )
        finally:
            self.release(run)

        updated = result.model_copy(
            update={
                "run": run,
                "usage": usage,
                "session": await run_blocking(
                    self.runs.store.load_session_record,
                    run.session_id,
                ),
            }
        )
        if run.status not in ACTIVE_RUN_STATUSES and not run.has_pending_continuation:
            await self.advance_session(run.session_id, run.history_epoch)
        return updated

    def release(self, run: RunRecord) -> None:
        if run.status not in ACTIVE_RUN_STATUSES:
            self.runs.events.finish_run_observers(run.run_id)
        if run.status != "running":
            self.release_resources(run.run_id)

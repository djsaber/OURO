from collections.abc import Callable
from dataclasses import dataclass

from ouro.kernel.ports.storage import UsageLedgerPort
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.values import now

from .attempt import RunAttempt


class BudgetExhausted(Exception):
    """An execution boundary reached a configured run limit."""


@dataclass(frozen=True, slots=True)
class RunLimits:
    usage: UsageLedgerPort
    root_limit: Callable[[SessionSnapshot, RunRecord, bool], str | None] = lambda s, r, m: None

    def check(self, attempt: RunAttempt, session: SessionSnapshot, *, model: bool) -> None:
        attempt.check_cancelled()
        run = attempt.run
        if root_reason := self.root_limit(session, run, model):
            raise BudgetExhausted(root_reason)
        if not run.budget:
            return
        elapsed = (now() - run.created_at).total_seconds()
        if model:
            totals = self.usage.query_run_usage(run.run_id)
            reason = run.budget.exceeded_reason(
                next_model_round=attempt.rounds + 1,
                input_tokens=totals.input_tokens,
                output_tokens=totals.output_tokens,
                elapsed_seconds=elapsed,
            )
            if reason:
                raise BudgetExhausted(reason)
        elif run.budget.max_elapsed_seconds and elapsed >= run.budget.max_elapsed_seconds:
            raise BudgetExhausted("elapsed_time")

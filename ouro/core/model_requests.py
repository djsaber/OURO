from __future__ import annotations

from dataclasses import dataclass

from ouro.core.cancellation import AbortSignal
from ouro.core.run_budget import RunPauseReason
from ouro.core.state import RunRecord, SessionRecord


@dataclass(frozen=True)
class RunModelRequest:
    session: SessionRecord
    run: RunRecord
    model_round: int
    turn_id: str
    abort_signal: AbortSignal
    prompt: str = ""
    tools: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ModelRequestBlocked:
    reason: RunPauseReason


@dataclass(frozen=True)
class ModelRequestFailed:
    error: str

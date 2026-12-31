from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict

from ouro.serialization import OuroModel

QueuedInputConsumptionMode = Literal["one_by_one", "all_at_once"]


class QueuedInputConfig(OuroModel):
    """Configure how eligible queued Session inputs are presented to the model."""

    model_config = ConfigDict(extra="forbid")
    consumption_mode: QueuedInputConsumptionMode = "one_by_one"

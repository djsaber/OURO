from __future__ import annotations

from typing import Literal

from ouro.serialization import OuroModel

QueuedInputConsumptionMode = Literal["one_by_one", "all_at_once"]


class QueuedInputConfig(OuroModel):
    """Configure how eligible queued Session inputs are presented to the model."""

    consumption_mode: QueuedInputConsumptionMode = "one_by_one"

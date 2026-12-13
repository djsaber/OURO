from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ouro.config.file import JsonConfigFile
from ouro.config.sections import optional_section, update_options
from ouro.serialization import OuroModel

QueuedInputConsumptionMode = Literal["one_by_one", "all_at_once"]


class QueuedInputConfig(OuroModel):
    """Configure how eligible queued Session inputs are presented to the model."""

    consumption_mode: QueuedInputConsumptionMode = "one_by_one"


class QueuedInputConfigManager:
    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root)

    @property
    def file(self) -> JsonConfigFile:
        return self._file

    def snapshot(self) -> QueuedInputConfig:
        return optional_section(
            "queued_inputs", self.file.read().get("queued_inputs"), QueuedInputConfig
        )

    def update(
        self,
        *,
        consumption_mode: QueuedInputConsumptionMode | None = None,
    ) -> QueuedInputConfig:
        return update_options(
            self.file,
            "queued_inputs",
            QueuedInputConfig,
            consumption_mode=consumption_mode,
        )


def queued_input_config_to_public_dict(config: QueuedInputConfig) -> dict[str, Any]:
    return config.model_dump(mode="json")

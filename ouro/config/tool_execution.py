from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import Field

from ouro.config.file import JsonConfigFile
from ouro.config.sections import optional_section, update_options
from ouro.core.base import OuroModel
from ouro.core.tool_batches import ToolExecutionMode


class ToolExecutionConfig(OuroModel):
    mode: ToolExecutionMode = "sequential"
    max_concurrency: int = Field(default=4, ge=1, le=64)
    max_output_chars: int = Field(default=100_000, ge=1024, le=10_000_000)


class ToolExecutionConfigManager:
    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root)

    @property
    def file(self) -> JsonConfigFile:
        return self._file

    def snapshot(self) -> ToolExecutionConfig:
        return optional_section(
            "tool_execution", self.file.read().get("tool_execution"), ToolExecutionConfig
        )

    def update(
        self,
        *,
        mode: ToolExecutionMode | None = None,
        max_concurrency: int | None = None,
        max_output_chars: int | None = None,
    ) -> ToolExecutionConfig:
        return update_options(
            self.file,
            "tool_execution",
            ToolExecutionConfig,
            mode=mode,
            max_concurrency=max_concurrency,
            max_output_chars=max_output_chars,
        )


def tool_execution_config_to_public_dict(config: ToolExecutionConfig) -> dict[str, Any]:
    return config.model_dump(mode="json")

from __future__ import annotations

from typing import Annotated

from pydantic import ConfigDict, Field, StrictBool

from ouro.kernel.tool import ToolExecutionMode
from ouro.serialization import OuroModel


class PtcConfig(OuroModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    tools: dict[Annotated[str, Field(pattern=r"\S")], StrictBool] = Field(default_factory=dict)

    def empty(self) -> bool:
        return not self.enabled and not self.tools


class ToolExecutionConfig(OuroModel):
    model_config = ConfigDict(extra="forbid")
    mode: ToolExecutionMode = "sequential"
    max_concurrency: int = Field(default=4, ge=1, le=64)
    max_output_chars: int = Field(default=100_000, ge=1024, le=10_000_000)
    ptc: PtcConfig = Field(default_factory=PtcConfig, exclude_if=PtcConfig.empty)

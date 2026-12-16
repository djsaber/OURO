from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from pydantic import ConfigDict, Field, StrictBool

from ouro.config.file import JsonConfigFile
from ouro.config.sections import optional_section
from ouro.kernel.tool import ToolExecutionMode
from ouro.serialization import OuroModel


class PtcConfig(OuroModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    tools: dict[Annotated[str, Field(pattern=r"\S")], StrictBool] = Field(default_factory=dict)

    def empty(self) -> bool:
        return not self.enabled and not self.tools


class ToolExecutionConfig(OuroModel):
    mode: ToolExecutionMode = "sequential"
    max_concurrency: int = Field(default=4, ge=1, le=64)
    max_output_chars: int = Field(default=100_000, ge=1024, le=10_000_000)
    ptc: PtcConfig = Field(default_factory=PtcConfig, exclude_if=PtcConfig.empty)


class ToolExecutionConfigManager:
    def __init__(
        self, root: str | Path | None = None, *, check_ptc: Callable[[], None] | None = None
    ) -> None:
        self._file = JsonConfigFile(root)
        self._check_ptc = check_ptc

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
        ptc_enabled: bool | None = None,
        ptc_tools: dict[str, bool | None] | None = None,
    ) -> ToolExecutionConfig:
        with self.file.edit() as document:
            name = "tool_execution"
            current = optional_section(name, document.get(name), ToolExecutionConfig)
            tools = current.ptc.tools.copy()
            for key, value in (ptc_tools or {}).items():
                if value is None:
                    tools.pop(key, None)
                else:
                    tools[key] = value
            changes = dict(
                mode=mode, max_concurrency=max_concurrency, max_output_chars=max_output_chars
            )
            values = current.model_dump() | {k: v for k, v in changes.items() if v is not None}
            values["ptc"] = {
                "enabled": current.ptc.enabled if ptc_enabled is None else ptc_enabled,
                "tools": tools,
            }
            saved = optional_section(name, values, ToolExecutionConfig)
            if ptc_enabled and self._check_ptc:
                self._check_ptc()
            document[name] = saved.model_dump(mode="json")
        return saved


def tool_execution_config_to_public_dict(config: ToolExecutionConfig) -> dict[str, Any]:
    return config.model_dump(mode="json")

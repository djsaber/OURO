"""Durable presentation preferences owned exclusively by the TUI."""

import json
import os
from collections.abc import Collection
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field, ValidationError, field_validator

from ouro.kernel.errors import ConfigError
from ouro.local.io import read_text_atomic, write_model_atomic
from ouro.serialization import OuroModel

MAX_RECENT_WORKSPACES = 20
SessionGrouping = Literal["date", "workspace"]


class TuiPreferences(OuroModel):
    model_config = ConfigDict(revalidate_instances="always")

    theme: str = "original"
    theme_saturation_level: int = Field(default=0, strict=True, ge=0, lt=32)
    welcome_style: str = Field(default="basic", pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
    reasoning_expanded: bool = False
    collapse_traces: bool = True
    show_harness_messages: bool = False
    input_draft_memory_enabled: bool = True
    session_grouping: SessionGrouping = "date"
    recent_actions: tuple[str, ...] = ()
    recent_workspaces: tuple[str, ...] = ()

    @field_validator("recent_actions")
    @classmethod
    def validate_recent_actions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > 3:
            raise ValueError("recent_actions must contain at most three entries")
        if any(not action.strip() for action in value):
            raise ValueError("recent_actions entries must not be empty")
        if len(set(value)) != len(value):
            raise ValueError("recent_actions entries must be unique")
        return value

    @field_validator("recent_workspaces")
    @classmethod
    def validate_recent_workspaces(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_RECENT_WORKSPACES:
            raise ValueError(
                f"recent_workspaces must contain at most {MAX_RECENT_WORKSPACES} entries"
            )
        if any(not workspace.strip() for workspace in value):
            raise ValueError("recent_workspaces entries must not be empty")
        if len(set(value)) != len(value):
            raise ValueError("recent_workspaces entries must be unique")
        return value


class TuiPreferencesStore:
    """Read and atomically replace the TUI-only preference artifact."""

    def __init__(self, root: str | Path | None = None, *, themes: Collection[str]) -> None:
        self.themes = themes
        root_value = root if root is not None else os.environ.get("OURO_HOME")
        ouro_home = Path(root_value) if root_value is not None else Path.home() / ".ouro"
        self.path = ouro_home / "config" / "tui.json"

    def validate(self, value: object) -> TuiPreferences:
        preferences = TuiPreferences.model_validate(value)
        if preferences.theme not in self.themes:
            raise ConfigError(
                f"invalid TUI preferences {self.path}: unknown TUI theme {preferences.theme!r}"
            )
        return preferences

    def load(self) -> TuiPreferences:
        if not self.path.exists():
            return TuiPreferences()
        try:
            raw = json.loads(read_text_atomic(self.path))
            return self.validate(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid TUI preferences {self.path}: {exc}") from exc
        except OSError as exc:
            raise ConfigError(f"could not read TUI preferences {self.path}: {exc}") from exc
        except ValidationError as exc:
            raise ConfigError(f"invalid TUI preferences {self.path}: {exc}") from exc

    def save(self, preferences: TuiPreferences) -> None:
        try:
            validated = self.validate(preferences)
        except ValidationError as exc:
            raise ConfigError(f"invalid TUI preferences {self.path}: {exc}") from exc
        write_model_atomic(self.path, validated)


__all__ = ["MAX_RECENT_WORKSPACES", "TuiPreferences", "TuiPreferencesStore"]

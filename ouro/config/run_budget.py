from __future__ import annotations

from pathlib import Path
from typing import Any

from ouro.config.file import JsonConfigFile
from ouro.core.errors import ConfigError
from ouro.core.run_budget import RunBudgetPolicy


class RunBudgetConfigManager:
    def __init__(self, root: str | Path | None = None) -> None:
        self.file = JsonConfigFile(root)

    def snapshot(self) -> RunBudgetPolicy:
        return _policy(self.file.read().get("run_budget", {}))

    def save(self, policy: RunBudgetPolicy) -> RunBudgetPolicy:
        validated = _policy(policy.model_dump())
        with self.file.edit() as document:
            _store_policy(document, validated)
        return validated

    def update(
        self,
        *,
        max_model_rounds: int | None = None,
        max_input_tokens: int | None = None,
        max_output_tokens: int | None = None,
        max_elapsed_seconds: float | None = None,
        clear: bool = False,
    ) -> RunBudgetPolicy:
        updates = {
            key: value
            for key, value in {
                "max_model_rounds": max_model_rounds,
                "max_input_tokens": max_input_tokens,
                "max_output_tokens": max_output_tokens,
                "max_elapsed_seconds": max_elapsed_seconds,
            }.items()
            if value is not None
        }
        if clear:
            if updates:
                raise ConfigError("clear cannot be combined with run budget limits")
            return self.save(RunBudgetPolicy())
        with self.file.edit() as document:
            current = _policy(document.get("run_budget", {}))
            updated = _policy({**current.model_dump(), **updates})
            _store_policy(document, updated)
        return updated


def _policy(value: object) -> RunBudgetPolicy:
    if not isinstance(value, dict):
        raise ConfigError("invalid run_budget config: expected object")
    try:
        return RunBudgetPolicy.model_validate(value)
    except ValueError as exc:
        raise ConfigError(f"invalid run_budget config: {exc}") from exc


def _store_policy(document: dict[str, Any], policy: RunBudgetPolicy) -> None:
    limits = run_budget_to_public_dict(policy)
    if limits:
        document["run_budget"] = limits
    else:
        document.pop("run_budget", None)


def run_budget_to_public_dict(policy: RunBudgetPolicy) -> dict[str, object]:
    return policy.model_dump(mode="json", exclude_none=True)

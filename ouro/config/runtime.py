"""Validated snapshots of the settings consumed at runtime boundaries."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Any, TypedDict, Unpack

from pydantic import ConfigDict, Field, field_validator

from ouro.config.compaction import CompactionConfig, CompactionModelConfig, CompactionRequestChanges
from ouro.config.file import JsonConfigFile
from ouro.config.permissions import PermissionConfig, validate_permission_tool_key
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.queued_inputs import QueuedInputConfig, QueuedInputConsumptionMode
from ouro.config.tool_execution import ToolExecutionConfig
from ouro.kernel.context import ContextBudget
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.kernel.reasoning import resolve_reasoning
from ouro.kernel.run import RunBudget
from ouro.kernel.tool import ToolExecutionMode
from ouro.kernel.values import JsonObject
from ouro.serialization import OuroModel


class RuntimeSettings(OuroModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    permissions: PermissionConfig = Field(default_factory=PermissionConfig)
    tool_execution: ToolExecutionConfig = Field(default_factory=ToolExecutionConfig)
    queued_inputs: QueuedInputConfig = Field(default_factory=QueuedInputConfig)
    run_budget: RunBudget = Field(default_factory=RunBudget)
    compaction: CompactionConfig = Field(default_factory=CompactionConfig)

    @field_validator("permissions", "tool_execution", "queued_inputs", mode="before")
    @classmethod
    def _optional_section(cls, value: object) -> object:
        return {} if value is None else value


class ToolExecutionUpdate(TypedDict, total=False):
    mode: ToolExecutionMode | None
    max_concurrency: int | None
    max_output_chars: int | None
    ptc_enabled: bool | None
    ptc_tools: dict[str, bool | None] | None


class RuntimeSettingsResolver:
    """Read once per revision and validate the complete document before publication."""

    def __init__(
        self, root: str | Path | None = None, *, check_ptc: Callable[[], None] | None = None
    ) -> None:
        self.file = JsonConfigFile(root)
        self._check_ptc = check_ptc
        self._lock = Lock()
        self._cached: tuple[tuple[int, int, int] | None, RuntimeSettings] | None = None

    def snapshot(self) -> RuntimeSettings:
        with self._lock:
            revision = self.file.revision()
            if self._cached is not None and self._cached[0] == revision:
                return self._cached[1]
            settings = self._parse(self.file.read())
            if self._cached is not None and settings == self._cached[1]:
                settings = self._cached[1]
            self._cached = revision, settings
            return settings

    @staticmethod
    def _parse(document: JsonObject) -> RuntimeSettings:
        try:
            return RuntimeSettings.model_validate(document)
        except ValueError as exc:
            raise ConfigError(f"invalid runtime configuration: {exc}") from exc

    def update(self, values: JsonObject) -> JsonObject:
        with self.file.edit() as document:
            document.update(values)
            self._parse(document)
        return document

    def _edit(
        self, section: str, change: Callable[[dict[str, Any]], None], *, check_model: bool = False
    ) -> RuntimeSettings:
        with self.file.edit() as document:
            raw = document.get(section)
            if raw is None:
                raw = {}
            if not isinstance(raw, dict):
                raise ConfigError(f"invalid {section} config: expected object")
            try:
                change(raw)
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
            document[section] = raw
            saved = self._parse(document)
            if check_model:
                self._validate_compaction_model_capabilities(saved.compaction.model)
            if section == "permissions":
                raw = saved.permissions.model_dump(exclude_defaults=True)
                document[section] = raw
            if not raw:
                document.pop(section)
        return saved

    def update_permissions(
        self,
        *,
        tool_policy: tuple[str, ToolPolicyOverride | None] | None = None,
        plugin_policy: tuple[str, ToolPolicyOverride | None] | None = None,
        reviewer_id: str | None = None,
        timeout_seconds: float | None = None,
    ) -> PermissionConfig:
        if tool_policy and plugin_policy:
            raise ConfigError("tool_policy and plugin_policy are mutually exclusive")

        def edit(raw: dict[str, Any]) -> None:
            for group, patch in (("tools", tool_policy), ("plugins", plugin_policy)):
                if patch:
                    key, value = patch
                    key = validate_permission_tool_key(key) if group == "tools" else key.strip()
                    if not key:
                        raise ConfigError("plugin id cannot be empty")
                    _patch(_object(raw, group), {key: value})
            if reviewer_id is not None:
                raw["reviewer_id"] = reviewer_id
            if timeout_seconds is not None:
                raw["reviewer_timeout_seconds"] = timeout_seconds

        return self._edit("permissions", edit).permissions

    def update_tool_execution(self, **options: Unpack[ToolExecutionUpdate]) -> ToolExecutionConfig:
        enabled = options.pop("ptc_enabled", None)
        tools = options.pop("ptc_tools", None)

        def edit(raw: dict[str, Any]) -> None:
            raw.update({k: v for k, v in options.items() if v is not None})
            if enabled is not None or tools:
                ptc = _object(raw, "ptc")
                if enabled is not None:
                    ptc["enabled"] = enabled
                if tools:
                    _patch(_object(ptc, "tools"), tools)
                if not ptc.get("enabled") and not ptc.get("tools"):
                    del raw["ptc"]
            if enabled and self._check_ptc:
                self._check_ptc()

        return self._edit("tool_execution", edit).tool_execution

    def update_queued_inputs(
        self, *, consumption_mode: QueuedInputConsumptionMode
    ) -> QueuedInputConfig:
        return self._edit(
            "queued_inputs", lambda raw: raw.update(consumption_mode=consumption_mode)
        ).queued_inputs

    def update_run_budget(
        self,
        *,
        max_model_rounds: int | None = None,
        max_input_tokens: int | None = None,
        max_output_tokens: int | None = None,
        max_elapsed_seconds: float | None = None,
        clear: bool = False,
    ) -> RunBudget:
        limits = dict(
            max_model_rounds=max_model_rounds,
            max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
            max_elapsed_seconds=max_elapsed_seconds,
        )
        changes = {k: v for k, v in limits.items() if v is not None}
        if clear and changes:
            raise ConfigError("clear cannot be combined with run budget limits")
        return self._edit(
            "run_budget", lambda raw: raw.clear() if clear else raw.update(changes)
        ).run_budget

    def set_auto_compaction(self, enabled: bool) -> None:
        self._edit("compaction", lambda raw: _object(raw, "policy").update(auto_enabled=enabled))

    def save_compaction(
        self, config: CompactionConfig, *, preserve_auto: bool = False
    ) -> CompactionConfig:
        def edit(raw: dict[str, Any]) -> None:
            data = config.model_dump(mode="json", exclude_none=True)
            if preserve_auto:
                data["policy"]["auto_enabled"] = _object(raw, "policy").get("auto_enabled", True)
            raw.clear()
            raw.update(data)

        return self._edit("compaction", edit, check_model=True).compaction

    def update_compaction_model(
        self,
        *,
        provider_id: str | None = None,
        endpoint_id: str | None = None,
        use_runtime_endpoint: bool = False,
        use_default_model: bool = False,
        clear: bool = False,
        **request: Unpack[CompactionRequestChanges],
    ) -> CompactionConfig:
        """Apply the submitted route and request edits in one configuration transaction."""
        dedicated = provider_id is not None or endpoint_id is not None
        if sum((use_runtime_endpoint, use_default_model, dedicated)) > 1:
            raise ConfigError("select only one compaction model route")
        if clear and (dedicated or use_runtime_endpoint or use_default_model or request):
            raise ConfigError("clear cannot be combined with compaction model options")

        def edit(raw: dict[str, Any]) -> None:
            model = _object(raw, "model")
            if clear:
                model.clear()
            elif use_runtime_endpoint or use_default_model:
                model.pop("provider_id", None)
                model.pop("endpoint_id", None)
                model["use_default_model"] = use_default_model
            elif dedicated:
                if provider_id is not None:
                    model["provider_id"] = provider_id
                if endpoint_id is not None:
                    model["endpoint_id"] = endpoint_id
                model.pop("use_default_model", None)
            _patch(model, request)
            if (reasoning := request.get("reasoning")) is not None:
                model["reasoning"] = asdict(reasoning)

        return self._edit("compaction", edit, check_model=True).compaction

    def _validate_compaction_model_capabilities(self, model: CompactionModelConfig) -> None:
        providers = ProviderConfigManager(self.file.root)
        if model.use_default_model:
            provider_id, endpoint_id = providers.require_default_route().split("/", 1)
        elif model.has_dedicated_endpoint:
            assert model.provider_id is not None
            assert model.endpoint_id is not None
            provider_id, endpoint_id = model.provider_id, model.endpoint_id
        else:
            return
        endpoint = providers.get_endpoint(provider_id, endpoint_id)
        if endpoint is None:
            return
        try:
            ContextBudget(
                context_window=endpoint.context_window, max_output_tokens=model.max_output_tokens
            )
        except ValueError as exc:
            raise ConfigError(f"invalid compaction request budget: {exc}") from exc
        if model.reasoning is None:
            return
        try:
            resolve_reasoning(endpoint.reasoning.capability, model.reasoning)
        except ValueError as exc:
            raise ConfigError(f"invalid compaction reasoning override: {exc}") from exc


def _object(raw: dict[str, Any], key: str) -> dict[str, Any]:
    value = raw.setdefault(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"invalid {key} config: expected object")
    return value


def _patch(target: dict[str, Any], changes: Mapping[str, object]) -> None:
    for key, value in changes.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value

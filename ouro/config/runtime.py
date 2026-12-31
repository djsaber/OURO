"""Validated snapshots of the settings consumed at runtime boundaries."""

from __future__ import annotations

from collections.abc import Callable, Container, Mapping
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
from ouro.config.skills import SKILL_DOMAINS, SKILL_GRANULARITIES, SkillDiscoveryConfig
from ouro.config.tool_execution import ToolExecutionConfig
from ouro.kernel.context import ContextBudget
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.kernel.reasoning import resolve_reasoning
from ouro.kernel.run import RunBudget
from ouro.kernel.skill import SkillPackageId
from ouro.kernel.tool import ToolExecutionMode
from ouro.kernel.values import JsonObject
from ouro.serialization import OuroModel


class RuntimeSettings(OuroModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    permissions: PermissionConfig = Field(default_factory=PermissionConfig)
    tool_execution: ToolExecutionConfig = Field(default_factory=ToolExecutionConfig)
    queued_inputs: QueuedInputConfig = Field(default_factory=QueuedInputConfig)
    run_budget: RunBudget = Field(default_factory=RunBudget)
    compaction: CompactionConfig = Field(default_factory=CompactionConfig)

    skills: SkillDiscoveryConfig = Field(default_factory=SkillDiscoveryConfig)

    @field_validator("*", mode="before")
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
            return RuntimeSettings.model_validate(document, extra="forbid")
        except ValueError as exc:
            raise ConfigError(f"invalid runtime configuration: {exc}") from exc

    def update(self, values: JsonObject) -> JsonObject:
        return self._commit(lambda doc: doc.update(values), values.keys())[0]

    def _commit(
        self,
        change: Callable[[dict[str, Any]], None],
        sections: Container[str],
        *,
        require_available: bool = False,
    ) -> tuple[JsonObject, RuntimeSettings]:
        with self.file.mutation(), self._lock:
            with self.file.edit() as document:
                try:
                    change(document)
                except ValueError as exc:
                    raise ConfigError(str(exc)) from exc
                saved = self._parse(document)
                if "compaction" in sections:
                    self._validate_compaction_model_capabilities(
                        saved.compaction.model, require_available
                    )
                if (
                    "tool_execution" in sections
                    and saved.tool_execution.ptc.enabled
                    and self._check_ptc
                ):
                    self._check_ptc()
                if "permissions" in sections:
                    document["permissions"] = saved.permissions.model_dump(exclude_defaults=True)
                for key in list(document):
                    if not document[key]:
                        del document[key]
            self._cached = self.file.revision(), saved
            return document, saved

    def _edit(
        self,
        section: str,
        change: Callable[[dict[str, Any]], None],
        *,
        require_available: bool = False,
        check_binding: bool = True,
    ) -> RuntimeSettings:
        def edit(document: dict[str, Any]) -> None:
            if document.get(section) is None:
                document[section] = {}
            change(_object(document, section))

        return self._commit(
            edit, (section,) if check_binding else (), require_available=require_available
        )[1]

    def set_package_enabled(self, identity: SkillPackageId, *, enabled: bool) -> None:
        def edit(raw: dict[str, Any]) -> None:
            disabled = SkillDiscoveryConfig.model_validate(raw).disabled_packages
            (disabled.discard if enabled else disabled.add)(identity)
            if disabled:
                raw["disabled_packages"] = [
                    asdict(i) for i in sorted(disabled, key=lambda i: (i.scope, i.folder))
                ]
            else:
                raw.pop("disabled_packages", None)

        self._edit("skills", edit)

    def update_loading(
        self, *, domains: Mapping[str, bool], granularities: Mapping[str, bool]
    ) -> SkillDiscoveryConfig:
        def edit(raw: dict[str, Any]) -> None:
            for field, choices, updates in (
                ("disabled_domains", SKILL_DOMAINS, domains),
                ("disabled_granularities", SKILL_GRANULARITIES, granularities),
            ):
                if unknown := set(updates).difference(choices):
                    raise ConfigError(f"unknown skill loading switch: {', '.join(sorted(unknown))}")
                disabled = set(raw.get(field, []))
                for name, enabled in updates.items():
                    (disabled.discard if enabled else disabled.add)(name)
                if disabled:
                    raw[field] = sorted(disabled)
                else:
                    raw.pop(field, None)

        return self._edit("skills", edit).skills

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

        return self._edit("tool_execution", edit, check_binding=enabled is True).tool_execution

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
        self._edit(
            "compaction",
            lambda raw: _object(raw, "policy").update(auto_enabled=enabled),
            check_binding=enabled,
        )

    def save_compaction(
        self, config: CompactionConfig, *, preserve_auto: bool = False
    ) -> CompactionConfig:
        def edit(raw: dict[str, Any]) -> None:
            data = config.model_dump(mode="json", exclude_none=True)
            if preserve_auto:
                data["policy"]["auto_enabled"] = _object(raw, "policy").get("auto_enabled", True)
            raw.clear()
            raw.update(data)

        return self._edit("compaction", edit, require_available=True).compaction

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

        return self._edit("compaction", edit).compaction

    def _validate_compaction_model_capabilities(
        self, model: CompactionModelConfig, require_available: bool
    ) -> None:
        providers = ProviderConfigManager(self.file.root)
        if model.use_default_model:
            provider_id, endpoint_id = providers.require_default_route().split("/", 1)
        elif model.has_dedicated_endpoint:
            assert model.provider_id is not None
            assert model.endpoint_id is not None
            provider_id, endpoint_id = model.provider_id, model.endpoint_id
        else:
            return
        provider = providers.get_provider(provider_id)
        endpoint = provider.endpoint(endpoint_id) if provider else None
        if require_available and (not provider or not provider.enabled or endpoint is None):
            raise ConfigError(f"model not found or disabled: {provider_id}/{endpoint_id}")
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

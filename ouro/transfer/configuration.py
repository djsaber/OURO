from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ouro.config.agents import AgentDefinitionsConfigManager
from ouro.config.compaction import CompactionConfigManager
from ouro.config.file import JsonConfigFile
from ouro.config.prompts import PromptConfigManager
from ouro.config.provider_templates import ProviderTemplate
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.providers.template_store import ProviderTemplateStore
from ouro.kernel.errors import ConfigError
from ouro.mcp.configuration import MCPConfigStore
from ouro.transfer.archive import ArchiveManifest, DataArchive, DataKind, DataTransferError


def export_configuration(home: Path, kind: DataKind) -> DataArchive:
    if kind == "provider-templates":
        ProviderTemplateStore(home).catalog()
    raw = JsonConfigFile(home, name=f"{kind}.json").read()
    if kind == "provider-templates" and not raw:
        raise DataTransferError("provider template catalog could not be loaded")
    validate_configuration(kind, raw)
    return DataArchive(ArchiveManifest(format="ouro-data", version=1, kind=kind, data=raw))


def import_configuration(home: Path, archive: DataArchive, *, replace: bool) -> int:
    kind = archive.manifest.kind
    if archive.files:
        raise DataTransferError("configuration archives cannot contain data files")
    raw = archive.manifest.data
    validate_configuration(kind, raw)
    target = JsonConfigFile(home, name=f"{kind}.json")
    with target.mutation():
        existing = target.read()
        if existing and not replace:
            raise DataTransferError(f"{kind} configuration exists; use --replace to replace it")
        if kind == "providers":
            _validate_compaction_reference(home, raw)
        target.write(raw)
    return 1


def validate_configuration(kind: DataKind, raw: dict[str, Any]) -> None:
    try:
        if kind == "provider-templates":
            _validate_templates(raw)
            return
        if set(raw) - {kind}:
            raise DataTransferError(f"unexpected root fields in {kind} configuration")
        if kind == "providers":
            ProviderConfigManager.parse_raw(raw, include_builtin=False)
        elif kind == "mcp":
            MCPConfigStore.parse_raw(raw)
        elif kind == "agents":
            AgentDefinitionsConfigManager.parse_raw(raw)
        elif kind == "prompts":
            PromptConfigManager.parse_raw(raw)
        else:
            raise DataTransferError(f"unsupported configuration kind: {kind}")
    except (ConfigError, ValidationError, TypeError, ValueError) as exc:
        raise DataTransferError(f"invalid {kind} configuration in archive") from exc


def _validate_templates(raw: dict[str, Any]) -> None:
    templates = raw.get("templates")
    if not isinstance(templates, dict):
        raise DataTransferError("provider templates must be an object")
    for key, value in templates.items():
        if not isinstance(value, dict):
            raise DataTransferError("invalid provider template entry")
        template = ProviderTemplate.model_validate(value)
        if key != template.template_id:
            raise DataTransferError("provider template identity does not match its key")


def _validate_compaction_reference(home: Path, raw: dict[str, Any]) -> None:
    model = CompactionConfigManager(home).snapshot().model
    if not model.has_configured_route:
        return
    snapshot = ProviderConfigManager.parse_raw(raw, include_builtin=True)
    if model.use_default_model:
        try:
            snapshot.require_default_route()
        except ConfigError as exc:
            raise DataTransferError("import would invalidate the default model") from exc
        return
    provider = snapshot.provider(model.provider_id or "")
    if provider is None or provider.endpoint(model.endpoint_id) is None:
        raise DataTransferError("import would invalidate the configured compaction model")

"""Local provider template overlay: pure inline catalog merged with sparse user overrides.

The inline catalog in ``provider_templates`` stays the single source of truth.
Reads never create or mutate ``config/provider-templates.json``. When present,
that file holds only sparse user overrides (such as ``{"enabled": false}`` for a
shipped template) or full user-defined templates.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from ouro.config.endpoints import _SENSITIVE_PUBLIC_KEYS
from ouro.config.file import JsonConfigFile
from ouro.config.provider_templates import ProviderTemplate, get_provider_template
from ouro.config.provider_templates import (
    provider_templates as inline_provider_templates,
)
from ouro.kernel.errors import ConfigError
from ouro.serialization import OuroModel


class ProviderTemplateEntry(OuroModel):
    """One catalog template together with its origin and availability."""

    template: ProviderTemplate
    origin: Literal["inline", "custom"]
    enabled: bool = True

    @classmethod
    def from_override(cls, template_id: str, raw: dict[str, Any]) -> ProviderTemplateEntry:
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError("enabled must be boolean")
        toggle = raw.keys() == {"enabled"}
        template = (
            get_provider_template(template_id) if toggle else ProviderTemplate.model_validate(raw)
        )
        if template.template_id != template_id:
            raise ConfigError("template_id does not match mapping key")
        return cls(template=template, origin="inline" if toggle else "custom", enabled=enabled)


class ProviderTemplateCatalogSnapshot(OuroModel):
    entries: tuple[ProviderTemplateEntry, ...]
    notices: tuple[str, ...] = ()
    config_path: Path

    def get_entry(self, template_id: str) -> ProviderTemplateEntry:
        normalized = template_id.strip().casefold()
        for entry in self.entries:
            if entry.template.template_id == normalized:
                return entry
        available = ", ".join(sorted(entry.template.template_id for entry in self.entries))
        raise ConfigError(f"provider template not found: {template_id}; available: {available}")


def _validation_summary(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:3]:
        location = ".".join(str(piece) for piece in error["loc"]) or "(root)"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def _plaintext_credential_notice(
    template_id: str,
    raw: Mapping[str, Any],
) -> str | None:
    stack: list[Any] = [raw]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if (
                    isinstance(key, str)
                    and key.lower() in _SENSITIVE_PUBLIC_KEYS
                    and isinstance(value, str)
                    and value
                ):
                    return (
                        f"provider template '{template_id}' has a possible plaintext"
                        f" credential at '{key}'; templates reference credentials"
                        f" through credential_env only"
                    )
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return None


class ProviderTemplateStore:
    """Serve shipped provider templates merged with optional sparse user overrides."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root, name="provider-templates.json")

    @property
    def config_path(self) -> Path:
        return self._file.path

    def catalog(self) -> ProviderTemplateCatalogSnapshot:
        notices: list[str] = []
        inline = {t.template_id: t for t in inline_provider_templates()}
        entries: dict[str, ProviderTemplateEntry] = {
            template_id: ProviderTemplateEntry(template=template, origin="inline")
            for template_id, template in inline.items()
        }

        if not self._file.path.exists():
            return self._snapshot(entries, notices, inline)

        try:
            raw_root = self._file.read()
        except ConfigError as exc:
            notices.append(
                "provider template file failed to load; the file was kept and the"
                f" inline catalog is used until it is fixed in place: {exc}"
            )
            return self._snapshot(entries, notices, inline)

        templates_raw = raw_root.get("templates", {})
        if not isinstance(templates_raw, dict):
            notices.append("provider template file root is invalid: 'templates' must be an object")
            return self._snapshot(entries, notices, inline)

        for template_id, raw in templates_raw.items():
            if not isinstance(raw, dict):
                notices.append(
                    f"provider template '{template_id}' skipped: entry must be an object"
                )
                continue
            notice = _plaintext_credential_notice(template_id, raw)
            if notice is not None:
                notices.append(notice)
            try:
                entry = ProviderTemplateEntry.from_override(template_id, raw)
            except (ValidationError, ConfigError) as exc:
                summary = _validation_summary(exc) if isinstance(exc, ValidationError) else str(exc)
                notices.append(
                    f"provider template '{template_id}' skipped; validation failed ({summary})"
                )
                entries.pop(template_id, None)
                continue

            if entry.origin == "custom" and template_id in inline:
                notices.append(
                    f"provider template '{template_id}' overrides the inline catalog;"
                    " the user-defined template wins"
                )
            entries[template_id] = entry

        return self._snapshot(entries, notices, inline)

    def get(self, template_id: str) -> ProviderTemplate:
        return self.get_entry(template_id).template

    def get_entry(self, template_id: str) -> ProviderTemplateEntry:
        return self.catalog().get_entry(template_id)

    def restore(self, template_id: str) -> ProviderTemplate:
        """Remove any local override for one shipped template."""

        normalized = template_id.strip().casefold()
        inline = {t.template_id: t for t in inline_provider_templates()}
        template = inline.get(normalized)
        if template is None:
            available = ", ".join(sorted(inline))
            raise ConfigError(
                f"provider template not found in the inline catalog: {template_id};"
                f" available: {available}"
            )
        with self._file.mutation():
            if not self._file.path.exists():
                return template
            try:
                raw_root = self._file.read()
            except ConfigError as exc:
                raise ConfigError(
                    f"cannot restore until the provider template file is fixed: {exc}"
                ) from exc
            templates_raw = raw_root.get("templates")
            if not isinstance(templates_raw, dict) or normalized not in templates_raw:
                return template
            del templates_raw[normalized]
            if not templates_raw and set(raw_root) == {"templates"}:
                self._file.path.unlink(missing_ok=True)
            else:
                self._file.write(raw_root)
        return template

    def _snapshot(
        self,
        entries: Mapping[str, ProviderTemplateEntry],
        notices: list[str],
        inline: Mapping[str, ProviderTemplate],
    ) -> ProviderTemplateCatalogSnapshot:
        ordered = (*inline, *sorted(entries.keys() - inline.keys()))
        return ProviderTemplateCatalogSnapshot(
            entries=tuple(entries[key] for key in ordered if key in entries),
            notices=tuple(notices),
            config_path=self._file.path,
        )

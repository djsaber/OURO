"""Built-in provider presets, explicitly ordered and queried by template ID."""

from __future__ import annotations

from importlib.resources import files

from pydantic import TypeAdapter

from ouro.config.provider_templates.schema import ProviderTemplate
from ouro.kernel.errors import ConfigError

__all__ = ["ProviderTemplate", "get_provider_template", "provider_templates"]

_PROVIDER_TEMPLATES = TypeAdapter(tuple[ProviderTemplate, ...]).validate_json(
    files(__package__).joinpath("catalog.json").read_bytes()
)

_TEMPLATES_BY_ID = {template.template_id: template for template in _PROVIDER_TEMPLATES}


def provider_templates() -> tuple[ProviderTemplate, ...]:
    return _PROVIDER_TEMPLATES


def get_provider_template(template_id: str) -> ProviderTemplate:
    normalized = template_id.strip().casefold()
    template = _TEMPLATES_BY_ID.get(normalized)
    if template is None:
        available = ", ".join(sorted(_TEMPLATES_BY_ID))
        raise ConfigError(f"provider template not found: {template_id}; available: {available}")
    return template

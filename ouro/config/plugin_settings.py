"""Editable package settings and the results displayed by local hosts."""

from typing import Any, Literal, Required, TypedDict

from pydantic import ConfigDict, Field, JsonValue

from ouro.kernel.values import ConfigurationIssue
from ouro.serialization import OuroModel, PluginCredentialBinding


class InstalledPlugin(OuroModel):
    name: str
    display_name: str
    version: str = ""
    description: str = ""
    authors: tuple[str, ...] = ()
    icon: str | None = None
    builtin: bool
    enabled: bool
    status: str
    configuration_supported: bool
    contributions: dict[str, list[str]] = Field(default_factory=dict)


class PluginActionResult(OuroModel):
    plugin_id: str
    status: str
    changed: bool = True


class PluginConfigurationCandidate(OuroModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    plugin_id: str
    values: dict[str, JsonValue]
    credential_refs: dict[str, PluginCredentialBinding]


class CredentialSlot(OuroModel):
    slot: str
    title: str
    description: str = ""
    required: bool = False


class PluginConfigurationView(OuroModel):
    name: str
    enabled: bool
    values: dict[str, JsonValue]
    credential_refs: dict[str, PluginCredentialBinding]
    schema_document: dict[str, Any] | None = Field(validation_alias="schema")
    issues: tuple[ConfigurationIssue, ...] = ()

    @property
    def credential_slots(self) -> tuple[CredentialSlot, ...]:
        slots = (self.schema_document or {}).get("x-ouro-credentials", {})
        return tuple(
            CredentialSlot.model_validate({"slot": k, "title": k} | v) for k, v in slots.items()
        )

    def candidate(self) -> PluginConfigurationCandidate:
        return PluginConfigurationCandidate(
            plugin_id=self.name,
            values=self.values.copy(),
            credential_refs=self.credential_refs.copy(),
        )


class PluginConfigurationPreview(OuroModel):
    candidate: PluginConfigurationCandidate
    valid: bool
    changed: bool
    issues: tuple[ConfigurationIssue, ...]


class PluginConfigurationResult(OuroModel):
    outcome: Literal["unchanged", "saved", "published"]
    status: str


class PluginCommandArgumentView(OuroModel):
    value: str
    description: str
    usage: str = ""


class PluginCommandView(OuroModel):
    command_id: str
    plugin_id: str
    name: str
    description: str = ""
    usage: str = ""
    argument_options: tuple[PluginCommandArgumentView, ...] = ()
    requires_session: bool = False


class PluginInstallOptions(TypedDict, total=False):
    source: Required[str]
    ref: str | None
    subdirectory: str | None

"""Typed JSON objects used by configuration and infrastructure adapters."""

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FieldSerializationInfo,
    SecretStr,
    TypeAdapter,
    field_serializer,
)

from ouro.kernel.content import ContentPart
from ouro.kernel.values import now as utc_now

ToolSource = Literal["builtin", "builtin_plugin", "user_plugin", "mcp"]
WireToolContent = str | list[Annotated[ContentPart, Field(discriminator="type")]]


class OuroModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


Metadata = dict[str, Any]


def metadata_field() -> Metadata:
    return {}


MetadataField = Field(default_factory=metadata_field)


DiagnosticSeverity = Literal["info", "warning", "error"]


class ApplicationDTO(OuroModel):
    """Base class for immutable values exposed to OURO hosts."""

    model_config = ConfigDict(frozen=True, defer_build=True)


class Diagnostic(ApplicationDTO):
    code: str
    severity: DiagnosticSeverity
    component: str
    message: str
    session_id: str | None = None
    run_id: str | None = None
    resource_id: str | None = None
    server_id: str | None = None
    plugin_id: str | None = None
    occurred_at: datetime = Field(default_factory=utc_now)
    recoverable: bool = False
    suggested_action: str | None = None
    metadata: Metadata = MetadataField


class ApplicationStartupReport(ApplicationDTO):
    """Host-neutral diagnostics produced while application resources start."""

    diagnostics: tuple[Diagnostic, ...] = ()


class InlinePluginCredential(OuroModel):
    """A persisted key, redacted unless explicitly serialized for storage or export."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    type: Literal["inline"] = "inline"
    value: SecretStr = Field(repr=False)

    @field_serializer("value", when_used="json")
    def _serialize_value(self, value: SecretStr, info: FieldSerializationInfo) -> str:
        if info.context and info.context.get("include_secrets"):
            return value.get_secret_value()
        return str(value)


PluginCredentialBinding = str | InlinePluginCredential
_BINDINGS = TypeAdapter(dict[str, PluginCredentialBinding])


def parse_credential_bindings(value: object) -> dict[str, PluginCredentialBinding]:
    try:
        return _BINDINGS.validate_python(value, strict=True)
    except ValueError:
        raise ValueError(
            "Credential bindings must map slots to env: references or inline key objects"
        ) from None


def credential_bindings_payload(bindings: Mapping[str, PluginCredentialBinding]) -> object:
    """Serialize credential bindings for private storage or an explicit export."""

    return _BINDINGS.dump_python(dict(bindings), mode="json", context={"include_secrets": True})


def resolve_credential_binding(
    binding: PluginCredentialBinding,
    resolve_reference: Callable[[str], str | None] | None,
) -> str | None:
    if isinstance(binding, InlinePluginCredential):
        return binding.value.get_secret_value()
    if resolve_reference is None:
        raise RuntimeError("credential resolver is unavailable")
    return resolve_reference(binding)

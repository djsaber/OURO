"""Shared parameter contracts and result construction for built-in tools."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue

from ouro.kernel.values import JsonObject
from ouro.kernel.values import now as utc_now
from ouro.tools.base import ToolInvocation, ToolResult


class BuiltinArguments(BaseModel):
    """The parameter contract used for both tool schemas and handler inputs."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _ToolParameterSchema(GenerateJsonSchema):
    def field_title_should_be_set(self, schema: object) -> bool:
        return False

    def _update_class_schema(
        self, json_schema: JsonSchemaValue, cls: type[Any], config: ConfigDict
    ) -> None:
        # Suppress the class-name fallback while leaving explicit model titles and extras intact.
        if config.get("title") is None and config.get("model_title_generator") is None:
            json_schema.setdefault("title", None)
        super()._update_class_schema(json_schema, cls, config)
        if json_schema.get("title") is None:
            json_schema.pop("title", None)


def tool_parameters(model: type[BaseModel]) -> JsonSchemaValue:
    return model.model_json_schema(schema_generator=_ToolParameterSchema)


def result_schema(**fields: str | JsonObject) -> JsonObject:
    """Describe structured fields without requiring success-only keys on errors."""
    return {
        "type": "object",
        "properties": {
            name: {"type": spec} if isinstance(spec, str) else spec for name, spec in fields.items()
        },
    }


def _json_integer(value: object) -> object:
    # JSON Schema integers include numbers with a zero fractional part. Python
    # handlers need int values for indexing and iteration; booleans stay invalid.
    return int(value) if isinstance(value, float) and value.is_integer() else value


JsonInteger = Annotated[int, BeforeValidator(_json_integer)]


def _tool_result(
    invocation: ToolInvocation,
    *,
    content: str,
    structured: dict[str, object] | None = None,
    is_error: bool = False,
) -> ToolResult:
    return ToolResult(
        tool_call_id=invocation.tool_call_id,
        tool_name=invocation.tool_name,
        content=content,
        structured=structured or {},
        is_error=is_error,
        ended_at=utc_now(),
    )

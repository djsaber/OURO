import pytest
from pydantic import JsonValue, ValidationError

from ouro.serialization.interactions import AnswerResolution, UnattendedResolution


def test_answer_resolution_keeps_opaque_json_and_user_provenance() -> None:
    value: JsonValue = {
        "type": "custom_form",
        "fields": [{"id": "region", "value": ["east", "west"]}],
    }

    resolution = AnswerResolution(value=value)

    assert resolution.kind == "answer"
    assert resolution.value == value
    assert resolution.resolved_by == "user"
    assert resolution.resolver_id is None


def test_host_policy_answer_requires_resolver_identity() -> None:
    with pytest.raises(ValidationError, match="requires resolver_id"):
        AnswerResolution(value=True, resolved_by="host_policy")


def test_user_answer_cannot_claim_policy_resolver_identity() -> None:
    with pytest.raises(ValidationError, match="cannot contain resolver_id"):
        AnswerResolution(value=True, resolver_id="ouro.unattended")


def test_unattended_resolution_has_distinct_non_answer_kind() -> None:
    resolution = UnattendedResolution(
        resolver_id="ouro.unattended",
        reason="Unattended mode does not wait for user input",
    )

    assert resolution.kind == "unattended"
    assert resolution.resolved_by == "host_policy"
    assert not hasattr(resolution, "value")


def test_tool_must_be_resumable_to_support_unattended_resolution() -> None:
    from ouro.tools import Tool, ToolDefinition, ToolRegistry, ToolResult

    with pytest.raises(ValueError, match="requires a resumable tool"):
        ToolRegistry().register(
            Tool(
                ToolDefinition(
                    name="Invalid", description="Invalid input handling.", supports_unattended=True
                ),
                handler=lambda call, context: ToolResult(
                    tool_name=call.tool_name, tool_call_id=call.tool_call_id
                ),
            )
        )

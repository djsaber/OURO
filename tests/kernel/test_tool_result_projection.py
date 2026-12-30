from copy import deepcopy

import pytest

from ouro.kernel.content import ImageContent, TextContent
from ouro.kernel.dialogue import project_provider_messages
from ouro.kernel.provider_input import ModelMessage, ToolCallRequest, ToolResultReference


def test_text_only_projection_can_expand_results_without_interleaving_a_batch():
    calls = [ToolCallRequest(id=f"call-{i}", name="Lookup") for i in range(2)]
    messages = [ModelMessage(role="assistant", tool_calls=calls)]
    messages.extend(
        ModelMessage(
            role="tool_result",
            content=[TextContent(text="done"), ImageContent(uri=f"https://host/{call.id}")],
            tool_result=ToolResultReference(tool_call_id=call.id, tool_name=call.name),
        )
        for call in calls
    )
    messages.append(ModelMessage.text(role="user", text="continue"))
    before = deepcopy(messages)

    fixed, projected = project_provider_messages(
        messages, contextual_media=True, system_prompt="instructions"
    )
    assert fixed == "instructions"
    assert [message.role for message in projected] == [
        "assistant",
        "tool_result",
        "tool_result",
        "user",
        "user",
        "user",
    ]
    assert [message.tool_result for message in projected[1:3]] == [
        message.tool_result for message in messages[1:3]
    ]
    assert "call-0" in projected[3].text_content
    assert "call-1" in projected[4].text_content
    assert projected[-1].text_content == "continue"
    assert messages == before
    assert project_provider_messages(messages, contextual_media=True, system_prompt=fixed) == (
        fixed,
        projected,
    )


def test_projection_rejects_an_unattributed_result():
    with pytest.raises(ValueError, match="reference"):
        project_provider_messages(
            [ModelMessage(role="tool_result")],
            system_prompt="",
        )

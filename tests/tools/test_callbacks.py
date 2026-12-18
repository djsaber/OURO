import pytest

from ouro.serialization.interactions import AnswerResolution
from ouro.tools import Tool, ToolDefinition, ToolExecutionContext, ToolInputRequest, ToolInvocation


async def test_resumable_tool_receives_original_context_request_and_answer():
    seen = []
    request = ToolInputRequest(data={"type": "question"})

    async def execute(invocation, context):
        seen.append((invocation, context))
        return request

    async def resume(invocation, resolution, request, context):
        seen.append((invocation, resolution, request, context))
        return request

    tool = Tool(
        definition=ToolDefinition(name="Question", description="Question", resumable=True),
        handler=execute,
        resume_handler=resume,
    )
    invocation = ToolInvocation(tool_name="Question", session_id="session", run_id="run")
    context = ToolExecutionContext()
    resolution = AnswerResolution(value="answer")
    assert await tool.execute(invocation, context=context) == request
    assert await tool.resume(invocation, resolution, request=request, context=context) == request
    assert seen == [(invocation, context), (invocation, resolution, request, context)]


@pytest.mark.parametrize("field", ["handler", "resume_handler"])
def test_invalid_handler_is_rejected_before_dispatch(field):
    arguments = {"handler": lambda invocation, context: None, field: lambda invocation: None}
    with pytest.raises(ValueError, match="signature"):
        Tool(definition=ToolDefinition(name="Invalid", description="Invalid"), **arguments)

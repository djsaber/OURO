import asyncio

import pytest

from ouro.kernel.cancellation import AbortSignal
from ouro.kernel.content import TextContent
from ouro.serialization.interactions import AnswerResolution
from ouro.tools import (
    Tool,
    ToolDefinition,
    ToolExecutionContext,
    ToolInputRequest,
    ToolInvocation,
    ToolRegistry,
    ToolResult,
)
from ouro.tools.base import ToolExecutionInterrupted
from ouro.tools.engine import invoke_native


def invoke(stage, handler, *, context=None):
    registry = ToolRegistry()
    registry.register(
        Tool(
            definition=ToolDefinition(name="Probe", description="Probe", resumable=True),
            handler=handler,
            resume_handler=handler,
        )
    )
    invocation = ToolInvocation(
        session_id="ses", run_id="run", tool_call_id="call", tool_name="Probe"
    )
    if stage == "resume":
        return invoke_native(
            registry,
            invocation,
            resolution=AnswerResolution(value="answer"),
            request=ToolInputRequest(data={"question": "continue?"}),
            context=context,
        )
    return invoke_native(registry, invocation, context=context)


@pytest.mark.parametrize("stage", ["execute", "resume"])
@pytest.mark.parametrize("kind", ["result", "input", "invalid", "wrong_identity"])
async def test_execute_and_resume_share_the_outcome_contract(stage, kind):
    calls = []
    value = {
        "result": ToolResult(tool_call_id="call", tool_name="Probe", content="answer"),
        "input": ToolInputRequest(data={"question": "next?"}),
        "invalid": None,
        "wrong_identity": ToolResult(tool_call_id="other", tool_name="Other", content="wrong"),
    }[kind]

    async def handler(invocation, *args):
        calls.append(invocation.tool_call_id)
        return value

    outcome = await invoke(stage, handler)

    assert calls == ["call"]
    if kind in {"result", "input"}:
        assert outcome == value
    else:
        assert outcome.tool_call_id == "call"
        assert outcome.tool_name == "Probe"
        assert outcome.is_error
        assert outcome.structured["error_type"] == "ToolResultContractError"


@pytest.mark.parametrize("stage", ["execute", "resume"])
async def test_handler_failure_keeps_its_operation_specific_message(stage):
    async def handler(invocation, *args):
        raise ValueError("synthetic failure")

    outcome = await invoke(stage, handler)

    action = "resume failed" if stage == "resume" else "failed"
    assert outcome.is_error
    assert outcome.content == f"Tool Probe {action}: [ValueError] synthetic failure"


@pytest.mark.parametrize("resume", [False, True])
async def test_published_native_result_owns_its_nested_content(tmp_path, resume):
    from ouro.bootstrap import build_engine
    from ouro.kernel.session import SessionMeta, SessionUiMeta
    from ouro.kernel.tool import ToolCallRecord, ToolOutcomeRecord
    from ouro.tools.engine import EngineTools

    returned = ToolResult(
        tool_call_id="one",
        tool_name="Probe",
        content=[TextContent(text="answer")],
        structured={"items": [1]},
        metadata={"labels": ["original"]},
    )

    def handler(invocation, *args):
        return returned

    registry = ToolRegistry()
    definition = ToolDefinition("Probe", "Probe", resumable=True)
    registry.register(Tool(definition, handler, handler))
    runtime = EngineTools(registry, lambda session, tool: "auto")
    async with build_engine(tmp_path) as engine:
        session = engine.sessions.create(SessionMeta(), SessionUiMeta())
        call = ToolCallRecord(
            "b", "one", 0, "Probe", interaction={"request": {"data": {"question": "Continue?"}}}
        )
        outcome = await runtime.invoke(session, call, answer={"value": "yes"} if resume else None)
    assert isinstance(outcome, ToolOutcomeRecord)
    returned.structured["items"].append(2)
    returned.metadata["labels"].append("changed")
    assert outcome.result["structured"] == {"items": [1]}
    assert outcome.result["metadata"] == {"labels": ["original"]}
    assert outcome.result["content"] == [{"type": "text", "text": "answer"}]


@pytest.mark.parametrize("stage", ["execute", "resume"])
@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_cancellation_settles_the_handler_before_returning(stage, cancel_caller):
    started, finalized = asyncio.Event(), asyncio.Event()
    signal = AbortSignal()

    async def handler(invocation, *args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finalized.set()

    execution = asyncio.create_task(
        invoke(stage, handler, context=ToolExecutionContext(signal=signal))
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        if cancel_caller:
            execution.cancel()
        else:
            signal.abort("stop")
        with pytest.raises(ToolExecutionInterrupted) as error:
            await asyncio.wait_for(execution, 5)
        assert error.value.propagate_cancel == cancel_caller
        if not cancel_caller:
            assert error.value.reason == "stop"
        assert finalized.is_set()
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)

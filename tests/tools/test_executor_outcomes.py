import asyncio
import threading

import pytest

from ouro.kernel.content import TextContent
from ouro.kernel.errors import ToolResultContractError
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

    if kind in {"result", "input"}:
        assert await invoke(stage, handler) == value
    else:
        with pytest.raises(ToolResultContractError):
            await invoke(stage, handler)
    assert calls == ["call"]


@pytest.mark.parametrize("stage", ["execute", "resume"])
async def test_handler_failure_propagates_to_host(stage):
    async def handler(invocation, *args):
        raise ValueError("synthetic failure")

    with pytest.raises(ValueError, match="synthetic failure"):
        await invoke(stage, handler)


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
    runtime = EngineTools(registry, lambda session, tool: "allow")
    async with build_engine(tmp_path) as engine:
        session = engine.sessions.create(SessionMeta(), SessionUiMeta())
        call = ToolCallRecord(
            "b", "one", 0, "Probe", interaction={"request": {"data": {"question": "Continue?"}}}
        )
        resolved = runtime.authorize(session, call, registry.get("Probe").definition)
        assert resolved is not None
        outcome = await resolved.invoke(call, {"value": "yes"} if resume else None)
    assert isinstance(outcome, ToolOutcomeRecord)
    returned.structured["items"].append(2)
    returned.metadata["labels"].append("changed")
    assert outcome.result["structured"] == {"items": [1]}
    assert outcome.result["metadata"] == {"labels": ["original"]}
    assert outcome.result["content"] == [{"type": "text", "text": "answer"}]


@pytest.mark.parametrize("stage", ["execute", "resume"])
async def test_cancellation_settles_async_handler_before_returning(stage):
    started, finalized = asyncio.Event(), asyncio.Event()
    context = ToolExecutionContext()

    async def handler(invocation, *args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finalized.set()

    execution = asyncio.create_task(invoke(stage, handler, context=context))
    try:
        await asyncio.wait_for(started.wait(), 5)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(execution, 5)
        assert context.is_aborted
        assert finalized.is_set()
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)


@pytest.mark.parametrize("returns_late", [False, True])
async def test_cancellation_signals_sync_handler_and_settles_thread(returns_late):
    started, finalized = threading.Event(), threading.Event()
    observed_cancel = threading.Event()

    def handler(invocation, *args):
        context = args[-1]
        started.set()
        try:
            assert context.cancel_event.wait(5)
            observed_cancel.set()
            if returns_late:
                return ToolResult(
                    tool_call_id=invocation.tool_call_id, tool_name="Probe", content="late"
                )
            context.raise_if_aborted()
        finally:
            finalized.set()
        pytest.fail("the tool context did not report cancellation")

    execution = asyncio.create_task(invoke("execute", handler, context=ToolExecutionContext()))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(execution, 5)
        assert observed_cancel.is_set()
        assert finalized.is_set()
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)

from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest
from pydantic import TypeAdapter

from ouro.kernel.content import TextContent
from ouro.kernel.ports.provider import ModelMetadata
from ouro.kernel.provider_input import (
    ModelMessage,
    ProviderContinuationArtifact,
    ToolCallRequest,
    ToolResultReference,
)
from ouro.providers import OpenAIChatCompletionsProvider
from ouro.providers.anthropic_messages.codec import messages_to_anthropic_messages
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.openai_chat_completions.codec import messages_to_chat_completions
from ouro.providers.openai_responses.codec import responses_input
from tests.providers.test_openai_chat_completions import FakeStreamingTransport, FakeTransport


@pytest.mark.parametrize("native_field", ["reasoning", "reasoning_content"])
@pytest.mark.parametrize("field", [None, "reasoning", "reasoning_content"])
def test_signed_reasoning_uses_only_the_declared_text_field(native_field, field):
    native = [{"type": "reasoning.text", "text": "Original.", "signature": "signed"}]
    assistant = ModelMessage(
        role="assistant",
        reasoning_content="Readable summary.",
        provider_continuation=ProviderContinuationArtifact(
            provider_id="p",
            protocol="openai-chat-completions",
            model_id="m",
            blocks=({native_field: native},),
        ),
    )
    wire = messages_to_chat_completions(
        [assistant],
        system_prompt="",
        provider_id="p",
        model_id="m",
        reasoning_text_field=field,
    )
    if field is None:
        assert wire == []
    else:
        expected = native if field == native_field else "Readable summary."
        assert wire == [{"role": "assistant", "content": "", field: expected}]


@pytest.mark.parametrize("target", ["chat", "responses", "messages"])
@pytest.mark.parametrize("foreign_state", [False, True])
@pytest.mark.parametrize("answer", ["Checking the file.", ""])
def test_unmapped_reasoning_stays_out_of_answers_without_losing_tool_history(
    target, foreign_state, answer
):
    assistant = ModelMessage(
        role="assistant",
        content=[TextContent(text=answer)] if answer else [],
        reasoning_content="The cause might be configuration; inspect before editing.",
        tool_calls=[ToolCallRequest(id="call_1", name="Read", arguments={"path": "a"})],
        provider_continuation=ProviderContinuationArtifact(
            provider_id="source",
            protocol="another-protocol",
            model_id="old-model",
            blocks=({"ciphertext": "source-only-state"},),
        )
        if foreign_state
        else None,
    )
    result = replace(
        ModelMessage.text(role="tool_result", text="Configuration is valid."),
        tool_result=ToolResultReference(tool_call_id="call_1", tool_name="Read"),
    )
    history = [
        TypeAdapter(ModelMessage).validate_json(TypeAdapter(ModelMessage).dump_json(m))
        for m in (assistant, result)
    ]
    before = [json.dumps(asdict(m)) for m in history]
    options = dict(system_prompt="", provider_id="target", model_id="new-model")
    if target == "chat":
        wire = messages_to_chat_completions(history, **options)
        assert wire[0]["tool_calls"][0]["id"] == wire[1]["tool_call_id"] == "call_1"
        assert wire[0]["content"] == answer
    elif target == "responses":
        wire = responses_input(history, scope=("account",), **options)["input"]
        assert wire[-2]["call_id"] == wire[-1]["call_id"] == "call_1"
        assert wire[:-2] == ([{"role": "assistant", "content": answer}] if answer else [])
    else:
        _, wire = messages_to_anthropic_messages(history, **options)
        assert wire[0]["content"][-1]["id"] == wire[1]["content"][0]["tool_use_id"] == "call_1"
        assert wire[0]["content"][:-1] == ([{"type": "text", "text": answer}] if answer else [])
    encoded = json.dumps(wire)
    assert assistant.reasoning_content not in encoded
    assert answer in encoded and "Configuration is valid." in encoded
    assert "source-only-state" not in encoded
    assert [json.dumps(asdict(m)) for m in history] == before


@pytest.mark.parametrize("target", ["chat", "responses", "messages"])
@pytest.mark.parametrize("content", [[], [TextContent(text="")]])
def test_omitted_reasoning_does_not_leave_an_empty_assistant_message(target, content):
    history = [
        ModelMessage.text(role="user", text="Question."),
        ModelMessage(role="assistant", content=content, reasoning_content="Unfinished thought."),
        ModelMessage.text(role="user", text="Continue."),
    ]
    options = dict(system_prompt="", provider_id="p", model_id="m")
    if target == "chat":
        wire = messages_to_chat_completions(history, **options)
        assert wire == [
            {"role": "user", "content": "Question."},
            {"role": "user", "content": "Continue."},
        ]
    elif target == "responses":
        wire = responses_input(history, scope=("account",), **options)["input"]
        assert wire == [
            {"role": "user", "content": "Question."},
            {"role": "user", "content": "Continue."},
        ]
    else:
        _, wire = messages_to_anthropic_messages(history, **options)
        assert wire == [
            {"role": "user", "content": [{"type": "text", "text": "Question."}]},
            {"role": "user", "content": [{"type": "text", "text": "Continue."}]},
        ]
    assert history[1].reasoning_content == "Unfinished thought."


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "output",
    [
        {"reasoning_content": "Check first."},
        {"reasoning": "Check first."},
        {"reasoning": [{"text": "Check first."}]},
        {"reasoning": [{"type": "text", "text": "Check first."}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "Check first.", "index": 0}]},
    ],
)
@pytest.mark.parametrize("field", [None, "reasoning", "reasoning_content"])
async def test_plain_reasoning_has_one_history_path_independent_of_response_spelling(
    streaming, output, field
):
    choice = {
        "delta" if streaming else "message": {"content": "Answer.", **output},
        "finish_reason": "stop",
    }
    transport = (
        FakeStreamingTransport([{"choices": [choice]}])
        if streaming
        else FakeTransport({"choices": [choice]})
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test"),
        transport=transport,
        reasoning_text_field=field,
    )
    model = ModelMetadata(
        provider_id=provider.provider_id, model_id="source", supports_streaming=streaming
    )
    events = [event async for event in provider.stream(model=model, messages=[])]
    assert not any(event.type == "continuation" for event in events)
    assistant = replace(
        ModelMessage.text(role="assistant", text="Answer."),
        reasoning_content="".join(event.reasoning_content or "" for event in events),
    )
    assert assistant.reasoning_content == "Check first."
    for model_id in ("source", "different"):
        _ = [
            event
            async for event in provider.stream(
                model=replace(model, model_id=model_id), messages=[assistant]
            )
        ]
    first, second = [r["payload"]["messages"][0] for r in transport.requests[-2:]]
    assert (
        first
        == second
        == {
            "role": "assistant",
            "content": "Answer.",
            **({field: "Check first."} if field else {}),
        }
    )

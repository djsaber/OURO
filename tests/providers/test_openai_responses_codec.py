from __future__ import annotations

from copy import deepcopy

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.content import ImageContent, TextContent
from ouro.kernel.message import MessageRecord
from ouro.kernel.provider_input import provider_message
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.providers.openai_responses.codec import (
    continuation_from_output,
    responses_input,
    responses_tools,
    responses_usage,
)
from ouro.providers.openai_responses.errors import OpenAIResponsesError
from ouro.providers.openai_responses.stream import OpenAIResponsesStreamDecoder
from ouro.serialization.messages import (
    ModelMessage,
    ProviderContinuationArtifact,
    ToolCallRequest,
    ToolResultReference,
)
from tests.providers.responses_fixtures import SCOPE, call, message, reasoning, terminal


def encode(messages, **kwargs):
    return responses_input(
        messages,
        system_prompt="system",
        provider_id="provider",
        model_id="model",
        scope=SCOPE,
        **kwargs,
    )


def test_user_image_blocks_keep_order_and_native_data_uri():
    uri = "data:image/png;base64,aW1hZ2U="
    message = ModelMessage(
        role="user",
        content=[TextContent(text="before"), ImageContent(uri=uri), TextContent(text="after")],
    )
    assert encode([message], supports_image_input=True)["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "before"},
                {"type": "input_image", "image_url": uri, "detail": "auto"},
                {"type": "input_text", "text": "after"},
            ],
        }
    ]
    with pytest.raises(OpenAIResponsesError):
        encode([message.model_copy(update={"role": "system"})], supports_image_input=True)


def artifact(items):
    return continuation_from_output(items, provider_id="provider", model_id="model", scope=SCOPE)


def assistant(items=None):
    return ModelMessage(
        role="assistant",
        content=[TextContent(text="canonical display")],
        tool_calls=[ToolCallRequest(id="call-1", name="echo", arguments={"round": 1})],
        provider_continuation=artifact(items or [reasoning(), message(), call()]),
    )


def test_input_preserves_system_order_canonical_calls_and_tool_result_references():
    canonical = assistant().model_copy(update={"provider_continuation": None})
    result = encode(
        [
            ModelMessage.text(role="system", text="second system"),
            ModelMessage.text(role="user", text="question"),
            canonical,
            ModelMessage(
                role="tool_result",
                content=[TextContent(text="result")],
                tool_result=ToolResultReference(tool_call_id="call-1", tool_name="echo"),
            ),
        ]
    )
    assert result == {
        "instructions": "system\n\nsecond system",
        "input": [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "canonical display"},
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "echo",
                "arguments": '{"round": 1}',
            },
            {"type": "function_call_output", "call_id": "call-1", "output": "result"},
        ],
    }


@pytest.mark.parametrize("encrypted", [False, True])
def test_complete_items_survive_persistence_and_replace_canonical_reconstruction(
    tmp_path, encrypted
):
    output = [
        reasoning(content=[{"type": "reasoning_text", "text": "analysis"}]),
        message(phase="commentary"),
        call(),
    ]
    if not encrypted:
        del output[0]["encrypted_content"]
    original = assistant(output)
    record = MessageRecord(
        "assistant",
        original.model_dump(mode="json")["content"]
        + [
            {"type": "tool_call", "tool_call_id": c.id, "name": c.name, "arguments": c.arguments}
            for c in original.tool_calls
        ],
        continuation=original.provider_continuation.model_dump(mode="json"),
    )
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(record,))
    with SQLiteStore(tmp_path) as store:
        [persisted] = store.query.list_messages(sid).messages
        restored = ModelMessage.model_validate(provider_message(persisted))
    request = encode([restored])
    assert request["input"] == output
    assert "scope" not in request and "format_version" not in request
    assert "canonical display" not in str(request)
    request["input"][0]["content"][0]["text"] = "changed"
    assert restored.provider_continuation.blocks[0]["items"] == output


def test_two_tool_rounds_replay_reasoning_and_results_without_rebuilding_calls():
    history = [ModelMessage.text(role="user", text="use echo twice")]
    expected = [{"role": "user", "content": "use echo twice"}]
    for number in (1, 2):
        output = [reasoning(id=f"rs-{number}"), call(number)]
        stream = OpenAIResponsesStreamDecoder(provider_id="provider", model_id="model", scope=SCOPE)
        stream.feed(terminal(output))
        events = stream.finish()
        continuation = next(event.continuation for event in events if event.type == "continuation")
        history.extend(
            [
                ModelMessage(
                    role="assistant",
                    provider_continuation=continuation,
                    tool_calls=[
                        ToolCallRequest(
                            id=f"call-{number}", name="echo", arguments={"round": number}
                        )
                    ],
                ),
                ModelMessage(
                    role="tool_result",
                    content=[TextContent(text=f"result-{number}")],
                    tool_result=ToolResultReference(
                        tool_call_id=f"call-{number}", tool_name="echo"
                    ),
                ),
            ]
        )
        expected.extend(
            [
                *output,
                {
                    "type": "function_call_output",
                    "call_id": f"call-{number}",
                    "output": f"result-{number}",
                },
            ]
        )
        assert encode(history)["input"] == expected


def test_function_call_without_optional_item_id_survives_persistence_and_replay():
    item = call()
    del item["id"]
    msg = assistant([item])
    restored = ModelMessage.model_validate_json(msg.model_dump_json())
    assert encode([restored])["input"] == [item]


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("scope", [], "invalid_continuation"),
        ("scope", "test-account", "invalid_continuation"),
        ("format_version", 2, "invalid_continuation"),
        ("format_version", True, "invalid_continuation"),
        ("items", [], "invalid_continuation"),
        ("items", [{"type": "new-executable-kind"}], "unsupported_output_item"),
        ("extra", True, "invalid_continuation"),
    ],
)
def test_malformed_matching_continuation_is_rejected(field, value, code):
    msg = assistant()
    msg.provider_continuation.blocks[0][field] = value
    with pytest.raises(OpenAIResponsesError) as failure:
        encode([msg])
    assert failure.value.code == code
    assert "opaque-ciphertext" not in str(failure.value)


@pytest.mark.parametrize("field", ["provider_id", "protocol", "model_id", "scope"])
def test_incompatible_continuation_uses_canonical_frame_without_mutating_history(field):
    msg = assistant()
    if field == "scope":
        msg.provider_continuation.blocks[0][field] = ["another-service", "another-account"]
    else:
        msg.provider_continuation = msg.provider_continuation.model_copy(
            update={field: "different"}
        )
    result = ModelMessage(
        role="tool_result",
        content=[TextContent(text="result")],
        tool_result=ToolResultReference(tool_call_id="call-1", tool_name="echo"),
    )
    saved = msg.model_dump_json()
    assert encode([msg, result]) == encode(
        [msg.model_copy(update={"provider_continuation": None}), result]
    )
    assert msg.model_dump_json() == saved


@pytest.mark.parametrize("protocol", ["openai-chat-completions", "anthropic-messages"])
def test_foreign_protocol_blocks_are_not_interpreted_as_responses(protocol):
    msg = assistant().model_copy(
        update={
            "provider_continuation": ProviderContinuationArtifact(
                provider_id="provider",
                protocol=protocol,
                model_id="model",
                blocks=({"private-format": "foreign-state"},),
            )
        }
    )
    matching = ModelMessage.text(role="assistant", text="hello").model_copy(
        update={"provider_continuation": artifact([message()])}
    )
    encoded = encode([msg, matching])["input"]
    assert encoded == [
        *encode([msg.model_copy(update={"provider_continuation": None})])["input"],
        message(),
    ]
    assert "foreign-state" not in str(encoded)


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [ToolCallRequest(id="wrong", name="echo", arguments={"round": 1})],
        [ToolCallRequest(id="call-1", name="echo", arguments={"round": 2})],
    ],
)
def test_replay_must_agree_with_canonical_tool_frame(calls):
    with pytest.raises(OpenAIResponsesError) as failure:
        encode([assistant().model_copy(update={"tool_calls": calls})])
    assert failure.value.code == "continuation_tool_mismatch"


@pytest.mark.parametrize(("role", "fields"), [(None, {"instructions": ""}), ("developer", {})])
def test_empty_instructions_preserve_text_only_input_without_an_account_binding(role, fields):
    result = responses_input(
        [ModelMessage.text(role="user", text="hi")],
        system_prompt="",
        system_prompt_message_role=role,
        provider_id="other",
        model_id="other",
        scope=(),
    )
    assert result == {**fields, "input": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize("inline", [False, True])
def test_developer_prefix_uses_projected_instructions_and_preserves_dialogue(inline):
    messages = [
        ModelMessage.text(role="system", text="extra"),
        ModelMessage.text(role="user", text="question"),
    ]
    result = encode(
        messages, system_prompt_message_role="developer", supports_inline_system_messages=inline
    )
    instructions = "system" if inline else "system\n\nextra"
    expected = [{"type": "message", "role": "developer", "content": instructions}]
    if inline:
        expected.append({"role": "system", "content": "extra"})
    expected.append({"role": "user", "content": "question"})
    assert result == {"input": expected}


def test_unsupported_images_and_missing_tool_reference_fail_instead_of_disappearing():
    for msg in [
        ModelMessage(role="user", content=[ImageContent(uri="https://image.test/a")]),
        ModelMessage(role="tool_result", content=[TextContent(text="result")]),
    ]:
        with pytest.raises(OpenAIResponsesError) as failure:
            encode([msg])
        assert failure.value.code == "unsupported_input"


def test_tools_keep_optional_parameters_without_forcing_strict_schema():
    tools = [
        {
            "name": "echo",
            "description": "repeat",
            "parameters_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": [],
            },
        }
    ]
    before = deepcopy(tools)
    encoded = responses_tools(tools)
    assert encoded == [
        {
            "type": "function",
            "name": "echo",
            "description": "repeat",
            "parameters": tools[0]["parameters_schema"],
            "strict": False,
        }
    ]
    encoded[0]["parameters"]["required"].append("text")
    assert tools == before


@pytest.mark.parametrize(
    "write_details,expected_write",
    [({}, 0), ({"cache_write_tokens": 0}, 0), ({"cache_write_tokens": 7}, 7)],
)
def test_usage_counts_cached_and_reasoning_as_subsets_and_leaves_cost_unknown(
    write_details, expected_write
):
    usage = responses_usage(
        {
            "input_tokens": 20,
            "output_tokens": 10,
            "input_tokens_details": {"cached_tokens": 5, **write_details},
            "output_tokens_details": {"reasoning_tokens": 4},
        }
    )
    assert usage.input_tokens == 20 and usage.output_tokens == 10 and usage.cache_read_tokens == 5
    assert usage.cache_write_tokens == expected_write
    assert usage.estimated_cost is None and responses_usage(None) is None


@pytest.mark.parametrize(
    "usage",
    [
        {},
        {"input_tokens": True, "output_tokens": 1},
        {"input_tokens": 20, "output_tokens": -1},
        {"input_tokens": 20, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 21}},
    ],
)
def test_invalid_usage_does_not_become_an_invented_zero(usage):
    with pytest.raises(OpenAIResponsesError, match="invalid_usage"):
        responses_usage(usage)


@pytest.mark.parametrize("written", [-1, True, "7", 1.5, None, 21])
def test_invalid_cache_write_usage_is_rejected(written):
    with pytest.raises(OpenAIResponsesError, match="invalid_usage"):
        responses_usage(
            {
                "input_tokens": 20,
                "output_tokens": 10,
                "input_tokens_details": {"cache_write_tokens": written},
            }
        )

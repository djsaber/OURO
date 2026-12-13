from copy import deepcopy

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.app.context.inspection import inspect_request, record_input
from ouro.kernel.content import ImageContent, TextContent
from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.message import MessageRecord, context_frames
from ouro.kernel.provider_input import provider_message, provider_order
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.providers.anthropic_messages.codec import messages_to_anthropic_messages
from ouro.providers.openai_chat_completions.codec import messages_to_chat_completions
from ouro.providers.openai_responses.codec import responses_input
from ouro.serialization.messages import (
    ModelMessage,
    ToolCallProducer,
    ToolCallRequest,
    ToolResultReference,
)
from ouro.serialization.provider import ProviderContext

URI = "data:image/png;base64,aW1hZ2U="


def encode(protocol, messages, *, image_input, audio_input=False, video_input=False):
    kwargs = dict(system_prompt="", provider_id="p", model_id="m", supports_image_input=image_input)
    if protocol == "responses":
        return responses_input(messages, scope=("scope",), **kwargs)["input"]
    if protocol == "messages":
        return messages_to_anthropic_messages(messages, **kwargs)[1]
    return messages_to_chat_completions(
        messages,
        supports_audio_input=audio_input,
        supports_video_input=video_input,
        **kwargs,
    )


def record(message: ModelMessage, *, turn_id: str | None = "turn") -> MessageRecord:
    fields = message.model_dump(mode="json")
    content = fields["content"]
    for call in message.tool_calls:
        content.append(
            {
                "type": "tool_call",
                "name": call.name,
                "arguments": call.arguments,
                "tool_call_id": call.id,
            }
        )
    if ref := message.tool_result:
        content = [
            {
                "type": "tool_result",
                "name": ref.tool_name,
                "tool_call_id": ref.tool_call_id,
                "producer": ref.producer.kind,
                "driver_id": ref.producer.driver_id,
                "is_error": ref.is_error,
                "result": {"content": content},
            }
        ]
    return MessageRecord(
        message.role,
        content,
        turn_id=turn_id,
        meta={
            "semantic_tag": message.semantic_tag,
            "semantic_attributes": dict(message.semantic_attributes),
        },
    )


def exchange():
    calls = [ToolCallRequest(id=f"call-{i}", name="Render", source_index=i) for i in range(2)]
    return [
        ModelMessage(role="assistant", tool_calls=calls),
        *[
            ModelMessage(
                role="tool_result",
                content=[
                    TextContent(text="before"),
                    ImageContent(uri=URI),
                    TextContent(text="after"),
                ],
                tool_result=ToolResultReference(
                    tool_call_id=call.id, tool_name=call.name, is_error=index == 1
                ),
            )
            for index, call in enumerate(calls)
        ],
    ]


@pytest.mark.parametrize("protocol", ["responses", "messages", "chat"])
def test_route_projection_preserves_canonical_results_and_degrades_without_image_input(protocol):
    messages = exchange()
    before = deepcopy(messages)
    wire = encode(protocol, messages, image_input=False)
    assert URI not in str(wire)
    assert str(wire).count("This model cannot view images.") == 2
    assert str(wire).count("Trying again or changing its size will not help.") == 2
    assert "endpoint" not in str(wire)
    expected = (
        "before\nThis model cannot view images. The image was not sent. "
        "Trying again or changing its size will not help.\nafter"
    )
    if protocol == "responses":
        results = [item["output"] for item in wire if item.get("type") == "function_call_output"]
    elif protocol == "messages":
        results = [item["content"] for item in wire[-1]["content"]]
    else:
        results = [item["content"] for item in wire if item["role"] == "tool"]
    assert results == [expected, expected]
    assert messages == before
    assert URI in str(encode("responses", messages, image_input=True))
    assert messages == before


def test_responses_embeds_ordered_native_content_in_each_function_output():
    wire = encode("responses", exchange(), image_input=True)
    results = [item for item in wire if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in results] == ["call-0", "call-1"]
    assert results[0]["output"] == [
        {"type": "input_text", "text": "before"},
        {"type": "input_image", "image_url": URI, "detail": "auto"},
        {"type": "input_text", "text": "after"},
    ]
    assert not any(item.get("role") == "user" for item in wire)


def test_messages_groups_native_tool_results_before_user_content():
    wire = encode("messages", exchange(), image_input=True)
    assert [item["role"] for item in wire] == ["assistant", "user"]
    results = wire[-1]["content"]
    assert [result["tool_use_id"] for result in results] == ["call-0", "call-1"]
    assert [result["is_error"] for result in results] == [False, True]
    assert results[0]["content"] == [
        {"type": "text", "text": "before"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "aW1hZ2U="},
        },
        {"type": "text", "text": "after"},
    ]


def test_chat_completions_finishes_all_tool_results_before_supplemental_messages():
    messages = exchange()
    messages.append(ModelMessage.text(role="user", text="next question"))
    wire = encode("chat", messages, image_input=True)
    assert [item["role"] for item in wire] == ["assistant", "tool", "tool", "user", "user", "user"]
    for index in range(2):
        result, context = wire[index + 1], wire[index + 3]
        assert result["tool_call_id"] == f"call-{index}"
        assert isinstance(result["content"], str)
        assert "The image is included below." in result["content"]
        assert URI not in result["content"]
        assert f"call-{index}" in str(context["content"])
        assert {"type": "image_url", "image_url": {"url": URI}} in context["content"]
    assert wire[-1]["content"] == "next question"


@pytest.mark.parametrize("protocol", ["responses", "messages", "chat"])
@pytest.mark.parametrize("image_input", [False, True])
def test_driver_result_preserves_media_as_input_without_fabricated_model_calls(
    protocol, image_input
):
    receipt = ModelMessage(
        role="tool_result",
        content=[
            TextContent(text="Rendered evidence"),
            ImageContent(uri=URI, media_type="image/png"),
        ],
        tool_result=ToolResultReference(
            tool_call_id="native-call",
            tool_name="Render",
            producer=ToolCallProducer(kind="driver", driver_id="example/run_drivers/review"),
        ),
    )
    messages = [ModelMessage.model_validate(provider_message(record(receipt)))]
    wire = encode(protocol, messages, image_input=image_input)
    assert ("aW1hZ2U=" in str(wire)) == image_input
    if not image_input:
        assert "This model cannot view images" in str(wire)
    assert "Rendered evidence" in str(wire)
    assert (
        '<driver-tool-result tool_name="Render" tool_call_id="native-call" is_error="false">'
        in str(wire)
    )
    assert [item["role"] for item in wire] == ["user"]
    assert all(not item.tool_calls for item in messages)
    assert not any(item.get("type") == "function_call_output" for item in wire)
    assert receipt.tool_result.producer.kind == "driver"
    assert receipt.tool_result.producer.driver_id == "example/run_drivers/review"


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
@pytest.mark.parametrize("inline", [False, True])
def test_consecutive_requests_preserve_causal_wire_prefix(protocol, inline):
    question = ModelMessage.text(role="user", text="Investigate")
    notice = ModelMessage.text(role="harness", text="Workspace ready", semantic_tag="environment")
    call, first, second = exchange()
    state = ModelMessage.text(role="harness", text="New state", semantic_tag="state")
    reply = ModelMessage.text(role="assistant", text="Done")
    follow_up = ModelMessage.text(role="user", text="Continue")
    timeline = [question, notice, call, second, state, first, reply, follow_up]
    records = [record(m) for m in timeline]

    def request(count):
        ordered = provider_order(tuple(records[:count]))
        assert len(ordered) == count
        context = ProviderContext(
            messages=[ModelMessage.model_validate(provider_message(m)) for m in ordered],
            system_prompt="Fixed instructions",
        )
        options = dict(
            system_prompt=context.system_prompt,
            provider_id="p",
            model_id="m",
            supports_image_input=False,
            supports_inline_system_messages=inline,
        )
        if protocol == "responses":
            payload = responses_input(context.messages, scope=(), **options)
            assert payload["instructions"] == "Fixed instructions"
            return payload["input"]
        if protocol == "messages":
            fixed, items = messages_to_anthropic_messages(context.messages, **options)
            assert fixed == "Fixed instructions"
            return items
        fixed, *items = messages_to_chat_completions(context.messages, **options)
        assert fixed == {"role": "system", "content": "Fixed instructions"}
        return items

    initial, after_tools, continued = (request(count) for count in (2, 6, 8))
    question_only = request(1)
    assert initial[: len(question_only)] == question_only
    assert after_tools[: len(initial)] == initial
    assert continued[: len(after_tools)] == after_tools
    assert request(8) == continued
    for tag in ("environment", "state"):
        [item] = [item for item in continued if f"<{tag}>" in str(item)]
        assert item["role"] == ("system" if inline else "user")
        assert str(item).count(f"</{tag}>") == 1
    if protocol == "messages":
        ids = [
            block["tool_use_id"]
            for item in after_tools
            for block in item["content"]
            if block["type"] == "tool_result"
        ]
    elif protocol == "responses":
        ids = [
            item["call_id"] for item in after_tools if item.get("type") == "function_call_output"
        ]
    else:
        ids = [item["tool_call_id"] for item in after_tools if item["role"] == "tool"]
    assert ids == ["call-1", "call-0"]
    assert str(after_tools).rindex("call-0") < str(after_tools).index("<state>")
    assert [m.role for m in records] == [m.role for m in timeline]


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
def test_inline_attachment_keeps_envelope_and_native_media_together_in_history(tmp_path, protocol):
    receipt = ModelMessage(
        role="harness",
        semantic_tag="attachments",
        content=[TextContent(text="Image"), ImageContent(uri=URI)],
    )
    history = tuple(record(m) for m in (ModelMessage.text(role="user", text="Inspect"), receipt))
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=history
        )
        history = store.query.list_messages(sid).messages
        prepared, _, _ = record_input(
            PreparedRequest(
                ModelRequestHeader("req", "default", {"previous_id": None}),
                "",
                context_frames(history),
            ),
            history,
        )
        store.ledger.commit_turn_step(sid, run, messages=(), request_header=prepared.header)
        saved = inspect_request(store.query, store.resources, sid, content=True)["provider_context"]
    messages = [
        ModelMessage.model_validate(provider_message(m))
        for f in prepared.frames
        for m in f.messages
    ]
    assert ProviderContext.model_validate(saved).messages == messages
    options = dict(
        system_prompt="",
        provider_id="p",
        model_id="m",
        supports_image_input=True,
        supports_inline_system_messages=True,
    )
    if protocol == "responses":
        wire = responses_input(messages, scope=(), **options)["input"]
    elif protocol == "messages":
        wire = messages_to_anthropic_messages(messages, **options)[1]
    else:
        wire = messages_to_chat_completions(messages, **options)
    assert [item["role"] for item in wire] == ["user", "user", "system"]
    assert wire[-2]["role"] == "user" and "aW1hZ2U=" in str(wire[-2])
    assert wire[-1]["role"] == "system"
    assert "<attachments>" in str(wire[-1]) and "</attachments>" in str(wire[-1])


def test_unidentified_turns_can_reuse_a_tool_call_id_without_rewriting_an_earlier_result():
    history = []
    for text in ("first result", "second result"):
        history.extend(
            [
                record(
                    ModelMessage(
                        role="assistant", tool_calls=[ToolCallRequest(id="call", name="Lookup")]
                    ),
                    turn_id=None,
                ),
                record(
                    ModelMessage(
                        role="tool_result",
                        content=[TextContent(text=text)],
                        tool_result=ToolResultReference(tool_call_id="call", tool_name="Lookup"),
                    ),
                    turn_id=None,
                ),
            ]
        )
    assert provider_order(tuple(history[:2])) == tuple(history[:2])
    assert provider_order(tuple(history)) == tuple(history)


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
def test_native_system_instruction_cannot_move_ahead_of_existing_dialogue(protocol):
    question = ModelMessage.text(role="user", text="Question")
    instruction = ModelMessage.text(role="system", text="New instructions")
    with pytest.raises(ValueError, match="inline system messages|unsupported_input"):
        encode(protocol, [question, instruction], image_input=False)

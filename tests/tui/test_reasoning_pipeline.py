import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from ouro.bootstrap import build_engine
from ouro.config.reasoning import reasoning_effort_preset
from ouro.kernel.ports.provider import ModelEndpoint, ModelMetadata
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.providers import OpenAIChatCompletionsProvider
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.http_transport import HttpxProviderHTTPTransport
from ouro.providers.reasoning import ReasoningPayloadEncoder
from ouro.tui.workspace.conversation.transcript import project_transcript_entries


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("reasoning_field", ["reasoning_content", "reasoning_details"])
async def test_max_effort_response_reaches_persisted_conversation_history(
    tmp_path: Path,
    streaming: bool,
    reasoning_field: str,
) -> None:
    reasoning = reasoning_effort_preset("openai-chat-completions-effort")
    requests = []
    native_reasoning = (
        "Checking the evidence."
        if reasoning_field == "reasoning_content"
        else [{"type": "reasoning.text", "text": "Checking the evidence.", "signature": "sig"}]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = {
            "choices": [
                {
                    "delta" if streaming else "message": {
                        "role": "assistant",
                        reasoning_field: native_reasoning,
                        "content": "The answer.",
                    },
                    "finish_reason": "stop",
                }
            ],
        }
        if streaming:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = OpenAIChatCompletionsProvider(
            HTTPConnection(base_url="https://example.test", provider_id="test"),
            reasoning_text_field="reasoning_content",
            transport=HttpxProviderHTTPTransport(client=client),
            reasoning_encoder=ReasoningPayloadEncoder(reasoning.profile),
        )
        adapter = ModelEndpoint(
            provider,
            ModelMetadata(
                model_id="test-model",
                provider_id="test",
                supports_streaming=streaming,
                reasoning=reasoning.capability,
            ),
        )

        def configured(options):
            return replace(
                adapter,
                model=replace(
                    adapter.model,
                    reasoning_request=ReasoningRequest(**options.get("reasoning") or {}),
                ),
            )

        async with build_engine(tmp_path, providers={"default": configured}) as engine:
            session = await engine.sessions.create_with_input(
                SessionMeta(reasoning={"effort": "max"}),
                SessionUiMeta(),
                QueuedInput({"text": "answer"}),
            )
            sid = session.meta.session_id
            run = await engine.serve_one()
            assert run is not None and run.status == "completed", run.error if run else None
            assert len(requests) == 1
            assert requests[0]["reasoning_effort"] == "max"
            messages = engine.sessions.query.list_messages(sid).messages
            assistant = messages[-1]
            assert assistant.reasoning_text == "Checking the evidence."
            assert (assistant.continuation is not None) == (reasoning_field == "reasoning_details")
            current = engine.sessions.query.get_latest_request(sid)
            assert current and current.settlement and not current.settlement.interrupted
            assert current.settlement.response_id == assistant.message_id
            assert current.settlement.at >= current.header.created_at
            entries = project_transcript_entries(
                tuple(messages),
                (),
                (),
                mutable_tool_call_keys=frozenset(),
            )
            assert [entry.reasoning for entry in entries if entry.reasoning] == [
                "Checking the evidence."
            ]
            assert entries[-1].text == "The answer."
            await engine.sessions.enqueue(sid, QueuedInput({"text": "continue"}))
            continued = await engine.serve_one()
            assert continued is not None and continued.status == "completed", continued
            assert (
                requests[1]["messages"][: len(requests[0]["messages"])] == requests[0]["messages"]
            )
            replayed = next(m for m in requests[1]["messages"] if m["role"] == "assistant")
            assert replayed[reasoning_field] == native_reasoning

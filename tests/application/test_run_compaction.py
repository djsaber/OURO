from __future__ import annotations

import json

import pytest

from ouro.application.runtime.service import RuntimeService
from ouro.application.sessions.service import SessionService
from ouro.config.compaction import CompactionConfig
from ouro.core.adapter import RuntimeAdapter
from ouro.core.compaction import (
    CompactionArtifact,
    CompactionPolicy,
    CompactionRequest,
    CompactionStrategyRegistry,
)
from ouro.core.input_content import InputSkillReference
from ouro.core.messages import ModelMessage
from ouro.core.provider import ModelMetadata, ProviderStreamEvent
from ouro.core.run_budget import RunBudgetPolicy
from ouro.providers.anthropic_messages.codec import messages_to_anthropic_messages
from ouro.providers.openai_chat_completions.codec import messages_to_chat_completions
from ouro.providers.openai_responses.codec import responses_input
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.sessions.backends.sqlite.store import SQLiteSessionStore
from ouro.skills import SkillDirectory
from ouro.tools import Tool, ToolDefinition, ToolRegistry, ToolResult
from tests.event_capture import recorded_events
from tests.session_storage import session_connection


class ToolLoopProvider:
    provider_id = "tool-loop"

    def __init__(self, rounds: int) -> None:
        self.rounds = rounds
        self.calls: list[list[ModelMessage]] = []
        self.system_prompts: list[str] = []

    async def stream(self, *, model, system_prompt="", messages, tools=None, request_context=None):
        self.calls.append(list(messages))
        self.system_prompts.append(system_prompt)
        completed = [
            int(message.tool_result.tool_call_id.removeprefix("read_"))
            for message in messages
            if message.tool_result
        ]
        next_read = max(completed, default=0) + 1
        if next_read <= self.rounds:
            yield ProviderStreamEvent.from_tool_call(
                {"id": f"read_{next_read}", "name": "ReadChunk", "arguments": {}}
            )
        else:
            yield ProviderStreamEvent(type="text_delta", text="finished")
        yield ProviderStreamEvent(type="done")


class RecordingSummary:
    strategy_id = "test.summary"
    version = "1"

    def __init__(self) -> None:
        self.requests: list[CompactionRequest] = []

    async def compact(self, request, *, signal=None):
        self.requests.append(request)
        return CompactionArtifact(summary=f"Progress summary {len(self.requests)}")


@pytest.mark.parametrize(
    ("skill_count", "restart", "store_type"),
    [
        (0, False, LocalSessionStore),
        (0, True, LocalSessionStore),
        (2, False, LocalSessionStore),
        (2, True, LocalSessionStore),
        (2, True, SQLiteSessionStore),
    ],
)
async def test_long_run_compacts_between_tool_rounds_and_continues(
    tmp_path, skill_count, restart, store_type
):
    skill_documents = []
    for index in range(skill_count):
        root = tmp_path / "skills" / f"skill-{index}"
        root.mkdir(parents=True)
        document = root / "SKILL.md"
        document.write_text(
            f"---\nname: skill-{index}\ndescription: Test instructions.\n---\n"
            f"Keep the exact active instruction {index}.\n",
            encoding="utf-8",
        )
        skill_documents.append(document)
    providers = []
    strategy = RecordingSummary()
    strategies = CompactionStrategyRegistry()
    strategies.register(strategy)
    executed = []

    def read_chunk(invocation, context):
        executed.append(invocation.tool_call_id)
        if len(executed) == 1:
            for document in skill_documents:
                document.unlink()
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content=f"Result {invocation.tool_call_id}: " + "x" * 1200,
        )

    tools = ToolRegistry()
    tools.register(
        Tool(
            definition=ToolDefinition(
                name="ReadChunk", description="Read one chunk.", effect="read_only"
            ),
            handler=read_chunk,
        )
    )
    database = tmp_path / ("sessions" if store_type is LocalSessionStore else "sessions.db")
    store = store_type(database)
    store.initialize()

    def create_runtime(*, pause=False):
        provider = ToolLoopProvider(rounds=10)
        providers.append(provider)
        return RuntimeService(
            store=store_type(database),
            adapter=RuntimeAdapter(
                provider,
                ModelMetadata(
                    model_id="tool-loop",
                    provider_id=provider.provider_id,
                    context_window=3000,
                    max_output_tokens=500,
                ),
            ),
            tools=tools,
            skill_directory=SkillDirectory(tmp_path),
            system_prompt="Keep the base system instructions.",
            additional_system_prompt="Keep the supplementary instructions.",
            run_budget=RunBudgetPolicy(max_model_rounds=6) if pause else RunBudgetPolicy(),
            compaction_strategies=strategies,
            compaction_config=CompactionConfig(
                strategy_id=strategy.strategy_id,
                policy=CompactionPolicy(trigger_ratio=0.6, target_ratio=0.2),
            ),
        )

    runtime = create_runtime(pause=restart)
    try:
        result = await runtime.run(
            "Complete this long task",
            skill_invocations=tuple(
                InputSkillReference(name=f"skill-{index}") for index in range(skill_count)
            ),
        )

        if restart:
            assert result.run.status == "paused"
            assert strategy.requests
            run_id = result.run.run_id
            await runtime.close()
            if skill_documents:
                saved = store.load_active_compaction(result.session.session_id)
                assert "retained_skill_message_ids" not in saved.model_dump()
                first_input = strategy.requests[0].messages[0]
                assert first_input.skill_activations
                legacy = saved.model_dump(mode="json") | {
                    "retained_skill_message_ids": [first_input.message_id]
                }
                with session_connection(store, result.session.session_id) as db:
                    db.execute(
                        "UPDATE compactions SET payload = ? WHERE compaction_id = ?",
                        (json.dumps(legacy), saved.compaction_id),
                    )
            store.save_run(
                result.run.model_copy(
                    update={"metadata": {**result.run.metadata, "run_budget": {}}}
                )
            )
            runtime = create_runtime()
            result = await runtime.continue_run(session_id=result.session.session_id)
            assert result.run.run_id == run_id

        calls = [call for provider in providers for call in provider.calls]
        system_prompts = [prompt for provider in providers for prompt in provider.system_prompts]
        assert result.run.status == "completed"
        assert result.final_text == "finished"
        assert executed == [f"read_{index}" for index in range(1, 11)]
        assert len(calls) == 11
        for index in range(skill_count):
            name = f'<skill name="skill-{index}"'
            assert name in system_prompts[0]
            assert all(name not in prompt for prompt in system_prompts[1:])
            assert all(name not in request.agent_system_prompt for request in strategy.requests)
        for instruction in (
            "Keep the base system instructions.",
            "Keep the supplementary instructions.",
        ):
            assert all(instruction in prompt for prompt in system_prompts)
            assert all(instruction in request.agent_system_prompt for request in strategy.requests)
            assert all(
                instruction not in message.text_content
                for request in strategy.requests
                for message in request.messages
            )
        assert len(strategy.requests) >= 2
        snapshot = store.load_session(result.session.session_id)
        assert [run.run_id for run in snapshot.runs] == [result.run.run_id]
        assert len(snapshot.messages) == 22
        assert all(message.run_id == result.run.run_id for message in snapshot.messages)
        assert all(request.run_id == result.run.run_id for request in strategy.requests)
        summarized_ids = [
            message.message_id for request in strategy.requests for message in request.messages
        ]
        assert len(summarized_ids) == len(set(summarized_ids))
        assert snapshot.messages[0].message_id in summarized_ids
        assert snapshot.messages[-2].message_id not in summarized_ids
        for index, record in enumerate(snapshot.compactions):
            assert record.trigger == "auto"
            assert record.estimated_tokens_before >= 1500
            assert record.estimated_tokens_after < record.estimated_tokens_before
            assert record.previous_compaction_id == (
                snapshot.compactions[index - 1].compaction_id if index else None
            )
            assert strategy.requests[index].previous_summary == (
                snapshot.compactions[index - 1].summary if index else None
            )
        for index, messages in enumerate(calls[1:], start=1):
            assert any(
                message.tool_result and message.tool_result.tool_call_id == f"read_{index}"
                for message in messages
            )
        for messages in calls:
            for index in range(skill_count):
                instructions = f"Keep the exact active instruction {index}."
                summarized = any(
                    m.text_content.startswith("<conversation-summary>") for m in messages
                )
                assert sum(m.text_content.count(instructions) for m in messages) == int(
                    not summarized
                )
                assert all(
                    message.role == "user"
                    for message in messages
                    if instructions in message.text_content
                )
        requests = [
            event
            for event in recorded_events(snapshot.session.session_id)
            if event.event_type == "model_request_started"
        ]
        assert [event.payload["round"] for event in requests] == list(range(1, 12))
        assert all(
            event.payload["context_metrics"]["estimated_input_tokens"] <= 2500 for event in requests
        )
        context = SessionService(store).context(result.session.session_id)
        assert context is not None
        assert context.provider_context.messages == calls[-1]

        await runtime.close()
        runtime = create_runtime()
        continued = await runtime.continue_run(
            session_id=result.session.session_id, allow_completed=True
        )
        assert continued.run.run_id != result.run.run_id
        assert len(store.load_session(result.session.session_id).compactions) == len(
            snapshot.compactions
        )
        await runtime.run("A separate task", session_id=result.session.session_id)
        calls.extend(providers[-1].calls)
        system_prompts.extend(providers[-1].system_prompts)
        assert len(set(system_prompts[1:] if skill_count else system_prompts)) == 1
        _assert_compaction_prefixes(calls, system_prompts)
    finally:
        await runtime.close()


def _wire_views(messages, system_prompt):
    common = dict(system_prompt=system_prompt, provider_id="tool-loop", model_id="tool-loop")
    chat = messages_to_chat_completions(messages, supports_image_input=False, **common)
    responses = responses_input(messages, scope=(), **common)
    system, anthropic = messages_to_anthropic_messages(
        messages, supports_image_input=False, **common
    )
    return (
        (chat[0]["content"], chat[1:]),
        (system, anthropic),
        (responses["instructions"], responses["input"]),
    )


def _assert_compaction_prefixes(calls, system_prompts):
    previous = None
    previous_summary = None
    for messages, system_prompt in zip(calls, system_prompts, strict=True):
        summaries = [
            message
            for message in messages
            if message.text_content.startswith("<conversation-summary>\n")
        ]
        assert len(summaries) <= 1
        assert all(message.role == "user" for message in summaries)
        summary = summaries[0].text_content if summaries else None
        views = _wire_views(messages, system_prompt)
        for system, _ in views:
            assert system == system_prompt
        if previous is not None and summary == previous_summary:
            for (_, old_messages), (_, new_messages) in zip(previous, views, strict=True):
                assert new_messages[: len(old_messages)] == old_messages
        previous = views
        previous_summary = summary

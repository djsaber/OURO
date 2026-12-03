import asyncio
from collections.abc import Sequence

import pytest

from ouro.application.runtime.service import RuntimeService
from ouro.config.queued_inputs import QueuedInputConfig
from ouro.core.adapter import RuntimeAdapter
from ouro.core.messages import MessageRecord, ModelMessage
from ouro.core.provider import ModelMetadata, ProviderCheckResult, ProviderStreamEvent
from ouro.core.run_budget import RunBudgetPolicy
from ouro.core.session_commits import SessionCommit
from ouro.core.session_controls import (
    AttributedSessionInput,
    AttributedSessionInputBatch,
    HostSessionInput,
)
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.tools import Tool, ToolDefinition, ToolRegistry, ToolResult
from tests.application.helpers import running_runtime_task
from tests.event_capture import recorded_events


class TurnGateProvider:
    provider_id = "turn-gate"

    def __init__(self) -> None:
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self.contexts: list[list[ModelMessage]] = []

    async def stream(self, *, model, system_prompt="", messages, tools=None, request_context=None):
        del model, system_prompt, tools
        self.contexts.append(list(messages))
        call_number = len(self.contexts)
        if call_number == 1:
            self.first_started.set()
            await self.release_first.wait()
        yield ProviderStreamEvent(type="text_delta", text=f"answer-{call_number}")
        yield ProviderStreamEvent(type="done")

    async def check_connection(
        self, model: ModelMetadata, *, request_context=None
    ) -> ProviderCheckResult:
        return ProviderCheckResult(
            provider_id=self.provider_id,
            ok=True,
            model_id=model.model_id,
        )


class ToolTurnGateProvider(TurnGateProvider):
    async def stream(self, *, model, system_prompt="", messages, tools=None, request_context=None):
        del model, system_prompt, tools
        self.contexts.append(list(messages))
        if len(self.contexts) == 1:
            self.first_started.set()
            await self.release_first.wait()
            yield ProviderStreamEvent.from_tool_call(
                {"id": "echo-1", "name": "Echo", "arguments": {}},
            )
            yield ProviderStreamEvent(type="done")
            return
        yield ProviderStreamEvent(type="text_delta", text="after-tool")
        yield ProviderStreamEvent(type="done")


def _runtime(tmp_path, *, consumption_mode: str):
    store = LocalSessionStore(tmp_path)
    store.initialize()
    provider = TurnGateProvider()
    runtime = RuntimeService(
        store=store,
        adapter=RuntimeAdapter(
            provider,
            ModelMetadata(model_id="turn-gate", provider_id=provider.provider_id),
        ),
        tools=ToolRegistry(),
        queued_input_config=QueuedInputConfig(consumption_mode=consumption_mode),
    )
    return store, provider, runtime


def _user_texts(messages: Sequence[MessageRecord | ModelMessage]) -> list[str]:
    return [message.text_content for message in messages if message.role == "user"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"mode": "steer"}, "same mode"),
        ({"driver_id": "other"}, "same Driver"),
        ({"generation_id": "other"}, "one owner"),
    ],
)
def test_attributed_batch_requires_consistent_delivery_and_owner(change, error):
    item = AttributedSessionInput(
        prompt="continue",
        plugin_id="dev.example.goal",
        contribution_id="goal",
        generation_id="generation_1",
        execution_contract_hash="contract_1",
    )
    with pytest.raises(ValueError, match=error):
        AttributedSessionInputBatch(inputs=(item, item.model_copy(update=change)))


@pytest.mark.asyncio
async def test_one_by_one_consumption_persists_an_attributed_input_batch_together(
    tmp_path,
    monkeypatch,
) -> None:
    store, provider, runtime = _runtime(tmp_path, consumption_mode="one_by_one")
    session = runtime.create_session(title="Atomic plugin input")
    common = {
        "plugin_id": "dev.example.goal",
        "contribution_id": "goal",
        "generation_id": "generation_1",
        "execution_contract_hash": "contract_1",
    }
    batch = AttributedSessionInputBatch(
        inputs=(
            AttributedSessionInput(
                prompt="create instruction",
                role="user",
                semantic_tag="goal-create",
                **common,
            ),
            AttributedSessionInput(prompt="exact objective", role="user", **common),
        )
    )
    persisted_batch_sizes: list[int] = []
    commit_session = store.commit_session

    def record_batch(request: SessionCommit):
        result = commit_session(request)
        persisted_batch_sizes.append(len(result.messages))
        return result

    monkeypatch.setattr(store, "commit_session", record_batch)
    provider.release_first.set()

    result = await runtime.submit_plugin_input_batch(batch, session_id=session.session_id)

    assert result.run.status == "completed"
    assert len(provider.contexts) == 1
    visible = _user_texts(provider.contexts[0])
    assert "<goal-create>" in visible[-2]
    assert "create instruction" in visible[-2]
    assert visible[-1] == "exact objective"
    assert 2 in persisted_batch_sizes
    snapshot = store.load_session(session.session_id)
    inputs = [message for message in snapshot.messages if message.role == "user"]
    assert [message.semantic_tag for message in inputs] == ["goal-create", None]
    assert len({message.run_id for message in inputs}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("consumption_mode", "expected_calls", "expected_run_count", "expected_contexts"),
    [
        (
            "one_by_one",
            3,
            1,
            [["initial"], ["initial", "steer-1"], ["initial", "steer-1", "steer-2"]],
        ),
        (
            "all_at_once",
            2,
            1,
            [["initial"], ["initial", "steer-1", "steer-2"]],
        ),
    ],
)
async def test_each_model_request_consumes_steering_in_fifo_order(
    tmp_path,
    consumption_mode,
    expected_calls,
    expected_run_count,
    expected_contexts,
) -> None:
    store, provider, runtime = _runtime(tmp_path, consumption_mode=consumption_mode)

    async with running_runtime_task(runtime, runtime.run("initial")) as first_task:
        await provider.first_started.wait()
        session = store.list_sessions()[0]
        await runtime.run("steer-1", session_id=session.session_id, queue_mode="steer")
        await runtime.run("steer-2", session_id=session.session_id, queue_mode="steer")
        provider.release_first.set()
        await first_task

        snapshot = store.load_session(session.session_id)
        assert len(provider.contexts) == expected_calls
        assert len(snapshot.runs) == expected_run_count
        assert [_user_texts(context) for context in provider.contexts] == expected_contexts
        assert not snapshot.session.pending_input_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("consumption_mode", "expected_calls", "expected_run_count", "last_context_users"),
    [
        ("one_by_one", 3, 3, ["initial", "follow-1", "follow-2"]),
        ("all_at_once", 2, 2, ["initial", "follow-1", "follow-2"]),
    ],
)
async def test_follow_up_inputs_are_consumed_at_run_boundaries_in_fifo_order(
    tmp_path,
    consumption_mode,
    expected_calls,
    expected_run_count,
    last_context_users,
) -> None:
    store, provider, runtime = _runtime(tmp_path, consumption_mode=consumption_mode)

    async with running_runtime_task(runtime, runtime.run("initial")) as first_task:
        await provider.first_started.wait()
        session = store.list_sessions()[0]
        await runtime.run("follow-1", session_id=session.session_id, queue_mode="follow_up")
        await runtime.run("follow-2", session_id=session.session_id, queue_mode="follow_up")
        provider.release_first.set()
        await first_task

        snapshot = store.load_session(session.session_id)
        assert len(provider.contexts) == expected_calls
        assert len(snapshot.runs) == expected_run_count
        assert _user_texts(provider.contexts[-1]) == last_context_users
        assert not snapshot.session.pending_input_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, "system"])
async def test_host_follow_up_preserves_message_role_and_attribution(tmp_path, role) -> None:
    store, provider, runtime = _runtime(tmp_path, consumption_mode="one_by_one")

    async with running_runtime_task(runtime, runtime.run("initial")) as first_task:
        await provider.first_started.wait()
        session = store.list_sessions()[0]
        receipt = await runtime.submit_host_input(
            HostSessionInput(
                prompt="Recover from the durable checkpoint.",
                mode="follow_up",
                title="Recovery",
                host_source_id="ouro.runtime/recovery",
                semantic_tag="runtime-recovery",
                **({"role": role} if role is not None else {}),
            ),
            session_id=session.session_id,
        )

        queued_event = recorded_events(session.session_id)[-1]
        assert receipt.session_id == session.session_id
        assert queued_event.payload["queue_id"] == receipt.queue_id
        assert queued_event.payload["source"] == "host"
        assert queued_event.payload["host_source_id"] == "ouro.runtime/recovery"
        provider.release_first.set()
        await first_task

        snapshot = store.load_session(session.session_id)
        host_message = next(
            message
            for message in snapshot.messages
            if message.metadata.get("session_input_source") == "host"
        )
        host_run = snapshot.runs[-1]

        assert host_message.role == (role or "harness")
        assert host_message.semantic_tag == "runtime-recovery"
        assert host_message.text_content == "Recover from the durable checkpoint."
        assert host_message.metadata["host_source_id"] == "ouro.runtime/recovery"
        assert provider.contexts[-1][-1].role == (role or "user")
        assert provider.contexts[-1][-1].text_content == (
            "<runtime-recovery>\nRecover from the durable checkpoint.\n</runtime-recovery>"
        )
        assert not hasattr(provider.contexts[-1][-1], "message_id")
        assert host_run.origin == "host"
        assert host_run.trigger == "host"
        assert host_run.initiator_id == "ouro.runtime/recovery"
        assert host_run.parent_run_id == snapshot.runs[0].run_id
        assert not snapshot.session.pending_input_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_steering_during_model_or_tool_execution_follows_the_tool_result(
    tmp_path, started
) -> None:
    store = LocalSessionStore(tmp_path)
    store.initialize()
    provider = ToolTurnGateProvider()
    tools = ToolRegistry()

    entered, finish = asyncio.Event(), asyncio.Event()

    async def echo(invocation, context):
        entered.set()
        await finish.wait()
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content="echo-result",
        )

    tools.register(
        Tool(
            definition=ToolDefinition(
                name="Echo",
                description="Echo a result.",
                permission_mode="auto",
            ),
            handler=echo,
        )
    )
    runtime = RuntimeService(
        store=store,
        adapter=RuntimeAdapter(
            provider,
            ModelMetadata(model_id="tool-gate", provider_id=provider.provider_id),
        ),
        tools=tools,
    )

    async with running_runtime_task(runtime, runtime.run("initial")) as first_task:
        await provider.first_started.wait()
        session = store.list_sessions()[0]
        if started:
            provider.release_first.set()
            await entered.wait()
        await runtime.run("Use the echo result", session_id=session.session_id, queue_mode="steer")
        provider.release_first.set()
        finish.set()
        await first_task

        before, after = provider.contexts
        assert after[: len(before)] == before
        history = store.load_session(session.session_id)
        assert len(history.runs) == 1 and history.runs[0].status == "completed"
        assert [message.role for message in after[len(before) :]] == [
            "assistant",
            "tool_result",
            "user",
        ]
        assert after[-2].text_content == "echo-result"
        assert after[-1].text_content == "Use the echo result"
        events = recorded_events(session.session_id)
        (delivered,) = [event for event in events if event.event_type == "queued_input_consumed"]
        assert delivered.turn_id == history.messages[-1].turn_id


@pytest.mark.asyncio
async def test_steering_is_delivered_to_the_request_that_can_run_after_a_budget_pause(tmp_path):
    store, provider, runtime = _runtime(tmp_path, consumption_mode="one_by_one")
    runtime.run_budget = RunBudgetPolicy(max_model_rounds=1)

    async with running_runtime_task(runtime, runtime.run("initial")) as running:
        await provider.first_started.wait()
        session = store.list_sessions()[0]
        await runtime.run("guidance", session_id=session.session_id, queue_mode="steer")
        provider.release_first.set()
        result = await running

        assert result.run.status == "paused"
        history = store.load_session(session.session_id)
        paused, successor = history.runs
        assert paused.run_id == result.run.run_id and successor.status == "completed"
        assert [(m.text_content, m.run_id) for m in history.messages if m.role == "user"] == [
            ("initial", paused.run_id),
            ("guidance", successor.run_id),
        ]
        assert [_user_texts(messages) for messages in provider.contexts] == [
            ["initial"],
            ["initial", "guidance"],
        ]


@pytest.mark.asyncio
async def test_steering_is_consumed_before_model_resume_after_approval(tmp_path) -> None:
    store = LocalSessionStore(tmp_path)
    store.initialize()
    provider = ToolTurnGateProvider()
    provider.release_first.set()
    tools = ToolRegistry()

    def echo(invocation, context):
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content="approved-result",
        )

    tools.register(
        Tool(
            definition=ToolDefinition(
                name="Echo",
                description="Echo an approved result.",
                permission_mode="approval",
            ),
            handler=echo,
        )
    )
    runtime = RuntimeService(
        store=store,
        adapter=RuntimeAdapter(
            provider,
            ModelMetadata(model_id="approval-gate", provider_id=provider.provider_id),
        ),
        tools=tools,
    )

    waiting = await runtime.run("initial")
    assert waiting.run.status == "waiting_approval"
    await runtime.run(
        "steer",
        session_id=waiting.session.session_id,
        queue_mode="steer",
    )
    completed = await runtime.approve_tool(
        session_id=waiting.session.session_id,
        run_id=waiting.run.run_id,
        approved=True,
    )

    assert completed.run.status == "completed"
    assert [message.role for message in provider.contexts[1]] == [
        "user",
        "assistant",
        "tool_result",
        "user",
    ]
    assert provider.contexts[1][-1].text_content == "steer"


@pytest.mark.asyncio
async def test_delivery_modes_keep_independent_boundaries_without_losing_queue_order(
    tmp_path,
) -> None:
    store, provider, runtime = _runtime(tmp_path, consumption_mode="one_by_one")

    async with running_runtime_task(runtime, runtime.run("initial")) as first_task:
        await provider.first_started.wait()
        session = store.list_sessions()[0]
        await runtime.run("follow", session_id=session.session_id, queue_mode="follow_up")
        await runtime.run("steer", session_id=session.session_id, queue_mode="steer")
        provider.release_first.set()
        await first_task

        snapshot = store.load_session(session.session_id)
        assert [_user_texts(context) for context in provider.contexts] == [
            ["initial"],
            ["initial", "steer"],
            ["initial", "steer", "follow"],
        ]
        assert [run.status for run in snapshot.runs] == ["completed", "completed"]

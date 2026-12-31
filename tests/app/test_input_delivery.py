"""Input batches, delivery boundaries and attribution through the engine."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from ouro.bootstrap import build_engine
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.context import PreparedRequest
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.run import RunBudget
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition
from ouro.sdk.plugins import Input, Result
from tests.app.support import ModelStub

from .support import reply, tool_call
from .test_engine_extensions import session


class GatedModel(ModelStub):
    def __init__(self, first: list[ProviderStreamEvent] | None = None):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.first = first or reply("first")
        self.requests: list[PreparedRequest] = []

    async def stream(self, request: PreparedRequest) -> AsyncIterator[ProviderStreamEvent]:
        self.requests.append(request)
        if len(self.requests) == 1:
            self.started.set()
            await self.release.wait()
            chunks = self.first
        else:
            chunks = reply("done")
        for chunk in chunks:
            yield chunk

    def users(self) -> list[list[str]]:
        return [
            [m.text for frame in req.frames for m in frame.messages if m.role == "user"]
            for req in self.requests
        ]


@pytest.mark.parametrize(
    ("consumption_mode", "delivery", "distinct_runs", "contexts"),
    [
        ("one_by_one", "steer", 1, [["start"], ["start", "a"], ["start", "a", "b"]]),
        ("all_at_once", "steer", 1, [["start"], ["start", "a", "b"]]),
        ("one_by_one", "follow_up", 3, [["start"], ["start", "a"], ["start", "a", "b"]]),
        ("all_at_once", "follow_up", 2, [["start"], ["start", "a", "b"]]),
    ],
)
async def test_eligible_inputs_reach_their_request_or_run_in_order(
    tmp_path, consumption_mode, delivery, distinct_runs, contexts
):
    settings = RuntimeSettingsResolver(tmp_path)
    settings.update_queued_inputs(
        consumption_mode="one_by_one" if consumption_mode == "all_at_once" else "all_at_once"
    )
    model = GatedModel()
    async with build_engine(tmp_path, providers={"default": lambda _: model}) as engine:
        sid = await session(engine, "start")
        async with asyncio.timeout(8):
            running = asyncio.create_task(engine.serve_one())
            await model.started.wait()
            for text in ("a", "b"):
                await engine.sessions.enqueue(sid, QueuedInput({"text": text}, mode=delivery))
            settings.update_queued_inputs(consumption_mode=consumption_mode)
            model.release.set()
            assert (await running).status == "completed"
            for _ in range(distinct_runs - 1):
                assert (await engine.serve_one()).status == "completed"
        messages = engine.sessions.query.list_messages(sid).messages
        assert len({m.run_id for m in messages}) == distinct_runs
        assert model.users() == contexts
        assert not engine.sessions.query.list_queued_inputs(sid)


@pytest.mark.parametrize(
    ("inputs", "reason"),
    [
        ((Input("a"), Input("b", mode="steer")), "delivery mode"),
        ((Input("a"), Input("b", driver_id="review")), "same driver"),
        ((Input("a", mode="steer", driver_id="review"),), "active driver"),
    ],
)
def test_command_result_requires_one_delivery_boundary(inputs, reason):
    with pytest.raises(ValueError, match=reason):
        Result("invalid", inputs=inputs)


async def test_command_steers_a_complete_batch_ahead_of_pending_follow_up(tmp_path):
    path = tmp_path / "command"
    path.mkdir()
    (path / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, Command, Input, PluginRegistration, Result\n"
        "async def guide(session, argument):\n"
        "    return Result('queued', inputs=(Input('Read carefully', tag='guide', mode='steer'),"
        " Input(argument, role='user', mode='steer')))\n"
        "def register(ctx):\n"
        "    return PluginRegistration(Capabilities(commands=(Command('guide','Guide',guide),)))\n",
        encoding="utf8",
    )
    model = GatedModel()
    async with build_engine(tmp_path, providers={"default": lambda _: model}) as engine:
        await engine.plugins.install(path, "guide")
        await engine.plugins.configure("guide", enabled=True)
        sid = await session(engine, "start")
        async with asyncio.timeout(8):
            running = asyncio.create_task(engine.serve_one())
            await model.started.wait()
            await engine.sessions.enqueue(sid, QueuedInput({"text": "later"}))
            result = await engine.plugins.command(sid, "guide", "same request")
            model.release.set()
            first = await running
            second = await engine.serve_one()
        assert first.status == second.status == "completed"
        assert first.run_id != second.run_id and len(model.requests) == 3
        unit = [
            m
            for f in model.requests[1].frames
            for m in f.messages
            if m.input_id in result["input_ids"]
        ]
        assert [(m.role, m.text, m.meta.session_input_source) for m in unit] == [
            ("harness", "Read carefully", "plugin"),
            ("user", "same request", "plugin"),
        ]
        assert all(m.run_id == first.run_id for m in unit)
        assert unit[0].meta.semantic_tag == "guide"
        assert unit[0].meta.session_input_batch_id == unit[1].meta.session_input_batch_id
        assert model.users() == [
            ["start"],
            ["start", "same request"],
            ["start", "same request", "later"],
        ]


@pytest.mark.parametrize("role", ["harness", "system"])
async def test_host_delivery_preserves_source_and_originating_run(tmp_path, role):
    model = GatedModel()
    async with build_engine(tmp_path, providers={"default": lambda _: model}) as engine:
        sid = await session(engine, "start")
        async with asyncio.timeout(8):
            running = asyncio.create_task(engine.serve_one())
            await model.started.wait()
            parent = engine.sessions.get(sid).state.active_run_id
            item = QueuedInput(
                {
                    "host_source_id": "runtime/recovery",
                    "parent_run_id": parent,
                    "role": role,
                    "semantic_tag": "recovery",
                    "text": "Check the saved result.",
                },
                source="host",
            )
            with engine.sessions.observe(sid) as events:
                assert (await events.get()).kind == "snapshot"
                receipt = await engine.sessions.enqueue(sid, item)
                accepted = await events.get()
                assert accepted.payload == {
                    "input_id": receipt.input_id,
                    "source": "host",
                    "host_source_id": "runtime/recovery",
                    "status": "pending",
                }
            model.release.set()
            assert (await running).run_id == parent
            follow = await engine.serve_one()
        assert follow.origin == "host"
        assert follow.checkpoint.initiator_id == "runtime/recovery"
        assert follow.checkpoint.parent_run_id == parent
        [message] = [
            m for f in model.requests[1].frames for m in f.messages if m.input_id == item.input_id
        ]
        assert (message.role, message.text) == (role, "Check the saved result.")
        assert message.meta.semantic_tag == "recovery"
        assert message.meta.host_source_id == "runtime/recovery"
        assert message.meta.session_input_source == "host"


@pytest.mark.parametrize("stage", ["model", "tool", "approval"])
async def test_steering_follows_tool_results_across_execution_and_approval(home, stage):
    model = GatedModel([tool_call("Echo"), ProviderStreamEvent("done")])
    with home(model) as h:
        entered, release = asyncio.Event(), asyncio.Event()
        invoke = h.runtime.invoke

        async def echo(*args, **kwargs):
            entered.set()
            await release.wait()
            return await invoke(*args, **kwargs)

        h.runtime.invoke = echo
        h.host.tools["Echo"] = ToolDefinition("Echo", "Echo")
        h.runtime.policy = "ask" if stage == "approval" else "allow"
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        async with asyncio.timeout(8):
            run = asyncio.create_task(h.engine.serve_one())
            await model.started.wait()
            if stage != "model":
                model.release.set()
            if stage == "tool":
                await entered.wait()
            if stage == "approval":
                waiting = await run
                assert waiting.suspend_reason == "approval"
            await h.sessions.enqueue(sid, QueuedInput({"text": "Use the result"}, mode="steer"))
            release.set()
            model.release.set()
            if stage == "approval":
                final = await h.engine.resume(
                    sid,
                    waiting.run_id,
                    expected_call=h.store.query.get_active_tool_batch(sid, waiting.run_id).calls[0],
                    answers={"call": {"approved": True}},
                )
            else:
                final = await run
        assert final.status == "completed", final.error
        history = [m for f in model.requests[1].frames for m in f.messages]
        assert [m.role for m in history] == ["user", "assistant", "tool_result", "user"]
        [block] = history[-2].content
        assert (block["tool_call_id"], block["is_error"], block["result"]) == (
            "call",
            False,
            {"content": "Echo"},
        )
        assert history[-1].text == "Use the result"
        assert all(m.run_id == final.run_id for m in history)


async def test_steering_survives_a_budget_pause_until_the_next_request(home):
    model = GatedModel()
    with home(model) as h:
        sid = h.create()
        h.engine.default_budget = lambda session: RunBudget(max_model_rounds=1)
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        async with asyncio.timeout(8):
            running = asyncio.create_task(h.engine.serve_one())
            await model.started.wait()
            await h.sessions.enqueue(sid, QueuedInput({"text": "guidance"}, mode="steer"))
            model.release.set()
            paused = await running
            assert paused.termination_reason == "paused"
            completed = await h.engine.serve_one()
        assert completed.status == "completed" and completed.run_id != paused.run_id
        inputs = [m for m in h.store.query.list_messages(sid).messages if m.input_id]
        assert [(m.text, m.run_id) for m in inputs] == [
            ("start", paused.run_id),
            ("guidance", completed.run_id),
        ]
        assert model.users() == [["start"], ["start", "guidance"]]


async def test_explicit_command_starts_its_owned_batch_after_history_truncation(tmp_path):
    model = GatedModel()
    model.release.set()
    async with build_engine(tmp_path, providers={"default": lambda _: model}) as engine:
        sid = await session(engine, "First request")
        assert (await engine.serve_one()).status == "completed"
        [user, answer] = engine.sessions.query.list_messages(sid).messages
        engine.sessions.truncate(sid, user.message_id, answer.message_id)
        assert engine.sessions.get(sid).state.queue_paused
        await engine.plugins.command(sid, "goal", "Inspect the report")
        assert not engine.sessions.get(sid).state.queue_paused
        [intro, objective] = engine.sessions.query.list_queued_inputs(sid)
        assert intro.source == objective.source == "plugin"
        assert (
            intro.payload["session_input_batch_id"] == objective.payload["session_input_batch_id"]
        )

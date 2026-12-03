from collections import deque

from ouro.core.inner_loop import InnerAgentLoop
from ouro.core.run_drivers import (
    DriverFinished,
    DriverModelResponse,
    DriverResume,
    DriverSuspended,
    DriverToolResult,
)
from ouro.core.tools import ToolCallRequest


class Scenario:
    def __init__(self, responses, *, suspended=False, completions=()):
        self.responses = deque(responses)
        self.suspended = suspended
        self.completions = deque(completions)
        self.executed = []
        self.reviewed = []
        self.requests = 0

    async def request_model(self):
        self.requests += 1
        return self.responses.popleft()

    async def execute_model_tools(self, response_id, *, checkpoint):
        self.executed.append((response_id, checkpoint))
        return DriverToolResult(self.suspended)

    async def may_finish(self, response_id):
        self.reviewed.append(response_id)
        return self.completions.popleft() if self.completions else True


def response(identity, text="", *, tool=False):
    return DriverModelResponse(
        identity,
        text,
        "reasoning",
        (ToolCallRequest(name="Write"),) if tool else (),
    )


async def test_default_driver_returns_on_native_wait_without_requesting_another_model():
    scenario = Scenario([response("action", tool=True)], suspended=True)
    outcome = await InnerAgentLoop(scenario.may_finish)(scenario, None)
    assert isinstance(outcome, DriverSuspended)
    assert scenario.executed == [("action", "turn")]
    assert scenario.requests == 1
    assert scenario.reviewed == []


async def test_default_resume_checks_completion_without_replaying_tools():
    scenario = Scenario(
        [response("candidate", "draft"), response("final", "accepted")],
        completions=[False, True],
    )
    outcome = await InnerAgentLoop(scenario.may_finish)(scenario, DriverResume("turn", ()))
    assert outcome == DriverFinished("accepted", response_id="final")
    assert scenario.executed == []
    assert scenario.reviewed == ["candidate", "final"]


async def test_default_driver_continues_after_completed_native_tools():
    scenario = Scenario([response("action", tool=True), response("answer", "finished")])
    outcome = await InnerAgentLoop(scenario.may_finish)(scenario, None)
    assert outcome == DriverFinished("finished", response_id="answer")
    assert scenario.executed == [("action", "turn")]
    assert scenario.requests == 2

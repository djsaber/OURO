from collections import deque

from ouro.kernel.driver import (
    DriverFinished,
    DriverResponse,
    DriverResume,
    DriverToolResult,
    InnerAgentLoop,
)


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


def response(identity, text=""):
    return DriverResponse(identity, text, ())


async def test_default_resume_checks_completion_without_replaying_tools():
    scenario = Scenario(
        [response("candidate", "draft"), response("final", "accepted")],
        completions=[False, True],
    )
    outcome = await InnerAgentLoop(scenario.may_finish)(scenario, DriverResume("turn", ()))
    assert outcome == DriverFinished("accepted", response_id="final")
    assert scenario.executed == []
    assert scenario.reviewed == ["candidate", "final"]

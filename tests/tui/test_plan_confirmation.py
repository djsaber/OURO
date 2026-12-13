from dataclasses import replace
from typing import Literal

import pytest
from textual.app import App, ComposeResult

from ouro.sdk.plugins.interactions import (
    PlanConfirmationAnswer,
    PlanConfirmationRequest,
    PlanOption,
)
from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.workspace.interactions.plan import PlanConfirmationPanel, project_plan_confirmation


def _interaction(*, plugin_class: Literal["builtin", "user"] = "builtin") -> PendingInteraction:
    request = PlanConfirmationRequest(
        plan_path="C:/private/session/plan.md",
        plan="# Plan\n\n1. Inspect.\n2. Implement.\n3. Verify.",
    )
    return PendingInteraction(
        kind="question",
        session_id="ses_1",
        run_id="run_1",
        tool_call_id="call_exit",
        tool_name="ExitPlanMode" if plugin_class == "builtin" else "UserConfirmPlan",
        request=request.to_json(),
        batch_id="batch",
        attempt=1,
    )


@pytest.mark.parametrize("plugin_class", ["builtin", "user"])
def test_project_plan_confirmation_uses_public_type_without_product_identity(plugin_class) -> None:
    projected = project_plan_confirmation(_interaction(plugin_class=plugin_class))

    assert projected is not None
    assert projected.plan == "# Plan\n\n1. Inspect.\n2. Implement.\n3. Verify."


@pytest.mark.parametrize("payload", [{"type": "plan_confirmation"}, {"type": "unknown"}, "text"])
def test_invalid_or_unrecognized_confirmation_uses_generic_input(payload) -> None:
    interaction = replace(_interaction(), request=payload)
    assert project_plan_confirmation(interaction) is None


class ReviewApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.answers: list[object] = []
        self.feedback_requests = 0

    def compose(self) -> ComposeResult:
        yield PlanConfirmationPanel()

    def on_plan_confirmation_panel_completed(self, event: PlanConfirmationPanel.Completed) -> None:
        self.answers.append(event.answer)

    def on_plan_confirmation_panel_feedback_requested(self) -> None:
        self.feedback_requests += 1


async def test_plan_option_can_be_reconsidered_and_a_revision_requires_feedback():
    request = PlanConfirmationRequest(
        "plan.md",
        "Choose a backup",
        (PlanOption("Local"), PlanOption("Remote", "Encrypted")),
        error="Choose a destination",
    )
    app = ReviewApp()
    async with app.run_test(size=(64, 19)) as pilot:
        panel = app.query_one(PlanConfirmationPanel)
        panel.show_request(PlanConfirmationRequest.from_json(request.to_json()))
        await pilot.press("enter", "down", "escape")
        assert panel.selected_action == "accept" and not app.answers
        await pilot.press("enter", "down", "enter", "enter")
        assert app.answers == [{"action": "accept", "option": "Remote"}]
        panel.show_request(request)
        await pilot.press("down", "enter")
        assert panel.awaiting_feedback and panel.selected_action is None
        assert app.feedback_requests == 1
        panel.accept_feedback("   ")
        panel.resume()
        await pilot.pause()
        assert app.feedback_requests == 2 and len(app.answers) == 1
        panel.accept_feedback("  Include recovery  ")
        panel.accept_feedback("Duplicate")
        await pilot.pause()
        assert app.answers[1:] == [{"action": "revise", "feedback": "Include recovery"}]
        panel.show_request(replace(request, options=(PlanOption("Local"),)))
        await pilot.press("enter")
        assert app.answers[-1] == {"action": "accept", "option": "Local"}
        panel.resume()
        await pilot.press("up", "enter")
        assert app.answers[-1] == {"action": "reject"}
        panel.hide_panel()
        panel.resume()
        assert not panel.display and panel.selected_action is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "other"},
        {"plan": None},
        {"error": 7},
        {"options": {}},
        {"options": ["A"]},
        {"options": [{"label": "  "}]},
        {"options": [{"label": "A", "description": 1}]},
        {"actions": []},
        {"actions": ["accept", "accept"]},
        {"actions": ["invalid"]},
    ],
)
def test_invalid_plan_wire_values_cannot_offer_a_decision(invalid):
    payload = PlanConfirmationRequest("plan.md", "Back up the project").to_json() | invalid
    with pytest.raises(ValueError):
        PlanConfirmationRequest.from_json(payload)
    assert project_plan_confirmation(replace(_interaction(), request=payload)) is None


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {"action": "delete"},
        {"action": "accept", "option": 1},
        {"action": "revise", "feedback": []},
    ],
)
def test_plan_answer_rejects_invalid_actions_and_metadata(invalid):
    with pytest.raises(ValueError):
        PlanConfirmationAnswer.from_json(invalid)

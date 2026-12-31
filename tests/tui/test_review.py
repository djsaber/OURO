from dataclasses import replace
from typing import Literal

import pytest
from textual.app import App, ComposeResult

from ouro.sdk.plugins.interactions import (
    ReviewAction,
    ReviewOption,
    ReviewRequest,
)
from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.workspace.interactions.review import ReviewPanel, project_review


def _interaction(*, plugin_class: Literal["builtin", "user"] = "builtin") -> PendingInteraction:
    request = ReviewRequest(
        title="Deployment",
        actions=(ReviewAction("publish", "Publish"),),
        body="# Plan\n\n1. Inspect.\n2. Implement.\n3. Verify.",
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
def test_project_review_uses_public_type_without_product_identity(plugin_class) -> None:
    projected = project_review(_interaction(plugin_class=plugin_class))

    assert projected is not None
    assert projected.body == "# Plan\n\n1. Inspect.\n2. Implement.\n3. Verify."


@pytest.mark.parametrize("payload", [{"type": "review"}, {"type": "unknown"}, "text"])
def test_invalid_or_unrecognized_confirmation_uses_generic_input(payload) -> None:
    interaction = replace(_interaction(), request=payload)
    assert project_review(interaction) is None


class ReviewApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.answers: list[object] = []
        self.feedback_requests = 0

    def compose(self) -> ComposeResult:
        yield ReviewPanel()

    def on_review_panel_completed(self, event: ReviewPanel.Completed) -> None:
        self.answers.append(event.answer)

    def on_reply_changed(self, event) -> None:
        if event.reply == "feedback":
            self.feedback_requests += 1


async def test_review_custom_actions_options_and_feedback():
    request = ReviewRequest(
        "Backup settings",
        "Choose a backup",
        (
            ReviewAction(
                "store",
                "Save",
                options=(ReviewOption("Local"), ReviewOption("Remote", "Encrypted")),
                prompt="Choose a location",
            ),
            ReviewAction(
                "comment", "Comment", feedback=True, prompt="Describe the restore procedure"
            ),
            ReviewAction("skip", "Skip"),
        ),
        error="Choose a destination",
    )
    app = ReviewApp()
    async with app.run_test(size=(64, 19)) as pilot:
        panel = app.query_one(ReviewPanel)
        panel.show_request(ReviewRequest.from_json(request.to_json()))
        await pilot.press("enter", "down", "escape")
        assert panel.selected_action == "store" and not app.answers
        await pilot.press("enter", "down", "enter", "enter")
        assert app.answers == [{"action": "store", "option": "Remote"}]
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
        assert app.answers[1:] == [{"action": "comment", "feedback": "Include recovery"}]
        panel.show_request(
            replace(
                request,
                actions=(
                    ReviewAction("store", "Save", options=(ReviewOption("Local"),)),
                    ReviewAction("skip", "Skip"),
                ),
            )
        )
        await pilot.press("enter")
        assert app.answers[-1] == {"action": "store", "option": "Local"}
        panel.resume()
        await pilot.press("up", "enter")
        assert app.answers[-1] == {"action": "skip"}
        panel.hide_panel()
        panel.resume()
        assert not panel.display and panel.selected_action is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "other"},
        {"body": None},
        {"error": 7},
        {"options": {}},
        {"options": ["A"]},
        {"options": [{"label": "  "}]},
        {"options": [{"label": "A", "description": 1}]},
        {"actions": []},
        {"actions": [{"key": "a", "label": "A"}] * 2},
        {"actions": [{"key": "a", "label": "A", "options": [{"label": "  "}]}]},
        {"actions": ["invalid"]},
    ],
)
def test_invalid_review_wire_values_cannot_offer_a_decision(invalid):
    payload = (
        ReviewRequest("Backups", "Back up the project", (ReviewAction("store", "Save"),)).to_json()
        | invalid
    )
    with pytest.raises(ValueError):
        ReviewRequest.from_json(payload)
    assert project_review(replace(_interaction(), request=payload)) is None


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {"action": "delete"},
        {"action": "store", "option": 1},
        {"action": "comment", "feedback": []},
    ],
)
def test_review_answer_rejects_invalid_actions_and_metadata(invalid):
    with pytest.raises(ValueError):
        ReviewRequest(
            "Backup",
            "Ready",
            (ReviewAction("store", "Save"), ReviewAction("comment", "Comment", feedback=True)),
        ).answer(invalid)

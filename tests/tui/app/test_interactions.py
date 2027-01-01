from pathlib import Path

import pytest
from textual.widgets import Static

from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.sdk.plugins.interactions import ReviewAction, ReviewRequest
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.interactions.review import ReviewPanel
from tests.app.support import Script, reply
from tests.app.test_engine import call
from tests.tui.helpers import (
    _wait_for_tool_approval,
    run_ready_app,
    visible_label,
    wait_for_observed_status,
)
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


def writes(*targets):
    calls = [
        call(
            "Write",
            {"path": str(path), "content": path.stem if len(targets) > 1 else "written"},
            index,
        )
        for index, path in enumerate(targets)
    ]
    return Script([*calls, ProviderStreamEvent("done")], reply())


@pytest.mark.asyncio
async def test_approval_panel_selects_with_arrows_and_resumes_run(
    window_client, tmp_path: Path
) -> None:
    target = tmp_path / "approved.txt"
    app = OuroTuiApp(
        client=await window_client(tmp_path, writes(target), configured=True),
        approval_mode="ask",
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("w", "r", "i", "t", "e", "enter")
        panel = await _wait_for_tool_approval(app, pilot, tool_call_id="call-0")

        assert app.state.session.projection is not None
        assert app.state.session.projection.pending_interaction is not None
        assert app.state.session.projection.pending_interaction.kind == "approval"
        composer = app.query_one(Composer)
        assert panel.has_focus is True
        assert panel.selected_approved is True
        assert composer.disabled is True
        title = visible_label(panel.query_one("#interaction-title", Static))
        controls = visible_label(panel.query_one("#interaction-controls", Static))
        assert title == "APPROVAL"
        assert "↑/↓ move" in controls and "Enter choose" in controls
        assert "←/→" not in controls

        await pilot.press("n")
        await pilot.pause()
        assert app.state.session.projection.pending_interaction is not None
        assert panel.selected_approved is True

        await pilot.press("left", "right")
        await pilot.pause()
        assert panel.selected_approved is True

        await pilot.press("down")
        assert panel.selected_approved is False

        await pilot.press("up")
        assert panel.selected_approved is True

        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="interaction")
        await wait_for_observed_status(pilot, status="completed")

        assert target.read_text(encoding="utf-8") == "written"
        assert app.state.session.projection.pending_interaction is None
        assert app.state.session.projection.activity.status == "completed"
        assert composer.disabled is False


@pytest.mark.asyncio
async def test_approval_panel_keeps_selected_action_visible_in_short_terminal(
    window_client,
    tmp_path: Path,
) -> None:
    target = tmp_path / "approved.txt"
    app = OuroTuiApp(
        client=await window_client(tmp_path, writes(target), configured=True),
        approval_mode="ask",
    )

    async with run_ready_app(app, size=(40, 12)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press(*"write", "enter")
        panel = await _wait_for_tool_approval(app, pilot, tool_call_id="call-0")

        assert panel.region.intersection(app.screen.region)
        await pilot.press("alt+down")
        assert panel.scroll_y > 0
        assert panel.selected_approved
        await pilot.press("alt+up")
        assert panel.scroll_y == 0

        await pilot.press("down")
        await pilot.pause()
        assert panel.selected_approved is False
        assert "Deny" in app.export_screenshot()
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="interaction")
        await wait_for_observed_status(pilot, status="completed")
        assert not panel.display
        assert not target.exists()


@pytest.mark.asyncio
async def test_serial_writes_advance_one_approval_at_a_time_without_stalling(
    window_client, tmp_path: Path
) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    app = OuroTuiApp(
        client=await window_client(tmp_path, writes(first, second), configured=True),
        approval_mode="ask",
    )

    async with run_ready_app(app, size=(100, 36)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("r", "u", "n", "enter")
        await _wait_for_tool_approval(app, pilot, tool_call_id="call-0", pending_count=1)

        assert app.state.session.projection is not None
        assert [
            interaction.tool_call_id
            for interaction in app.state.session.projection.pending_interactions
        ] == ["call-0"]
        title = app.query_one("#interaction-title", Static)
        assert visible_label(title) == "APPROVAL"

        await pilot.press("enter")
        await _wait_for_tool_approval(app, pilot, tool_call_id="call-1")

        assert app.state.session.projection.pending_interaction is not None
        assert app.state.session.projection.pending_interaction.tool_call_id == "call-1"
        assert app.query_one(InteractionBar).has_focus is True
        assert visible_label(title) == "APPROVAL"
        await _wait_until(
            lambda: first.exists() and first.read_text(encoding="utf-8") == "first",
            pilot,
            description="first approved write",
        )
        assert second.exists() is False

        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="interaction")
        await wait_for_observed_status(pilot, status="completed")

        assert first.read_text(encoding="utf-8") == "first"
        assert second.read_text(encoding="utf-8") == "second"
        assert app.state.session.projection.pending_interaction is None
        assert app.state.session.projection.activity.status == "completed"


@pytest.mark.asyncio
async def test_approval_panel_denies_selected_tool(window_client, tmp_path: Path) -> None:
    target = tmp_path / "denied.txt"
    app = OuroTuiApp(
        client=await window_client(tmp_path, writes(target), configured=True),
        approval_mode="ask",
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("w", "r", "i", "t", "e", "enter")
        panel = await _wait_for_tool_approval(app, pilot, tool_call_id="call-0")

        await pilot.press("down", "enter")
        await _wait_until(
            lambda: (
                app.state.session.projection is not None
                and app.state.session.projection.pending_interaction is None
                and not panel.display
            ),
            pilot,
            description="denied approval resolution",
        )

        assert target.exists() is False
        assert app.state.session.projection is not None
        assert app.state.session.projection.pending_interaction is None
        assert panel.display is False


@pytest.mark.asyncio
async def test_review_alt_arrows_page_document_without_moving_options(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    request = ReviewRequest(
        title="Report",
        actions=(ReviewAction("keep", "Keep"), ReviewAction("edit", "Edit")),
        body="# Long plan\n\n" + "\n".join(f"{index}. Verify step {index}." for index in range(30)),
    )

    async with run_ready_app(app, size=(60, 24)) as pilot:
        await pilot.pause()
        panel = app.query_one(ReviewPanel)
        panel.show_request(request)
        await pilot.pause()

        document = panel.query_one("#review-document")
        assert document.max_scroll_y > 0
        assert panel.selected_action == "keep"

        await pilot.press("alt+down")
        await pilot.pause()
        assert document.scroll_y > 0
        assert panel.selected_action == "keep"

        await pilot.press("alt+up")
        await pilot.pause()
        assert document.scroll_y == 0
        assert panel.selected_action == "keep"

        await pilot.press("down")
        assert panel.selected_action == "edit"


@pytest.mark.parametrize("review", [True, False])
async def test_failed_text_answer_can_be_retried_from_composer(
    window_client, tmp_path, monkeypatch, review
):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Retry"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    answers = []

    async def answer(*, interaction, answer):
        answers.append(answer)
        if len(answers) == 1:
            raise OSError("offline")

    monkeypatch.setattr(app.client.sessions, "answer", answer)
    request = (
        ReviewRequest(
            "Report", "Ready", (ReviewAction("comment", "Comment", feedback=True),)
        ).to_json()
        if review
        else {
            "questions": [
                {"id": "first", "question": "Start?", "options": ["Yes", "No"]},
                {"id": "last", "question": "Why?"},
            ]
        }
    )
    pending = PendingInteraction(
        kind="question",
        session_id=sid,
        run_id="run",
        tool_name="Survey",
        tool_call_id="call",
        batch_id="batch",
        attempt=1,
        request=request,
    )
    async with run_ready_app(app) as pilot:
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        await pilot.pause()
        await pilot.press("enter")
        composer = app.query_one(Composer)
        for text in ("first", "retry"):
            await _wait_until(
                lambda: composer.has_focus and not composer.disabled,
                pilot,
                description="reply input",
            )
            assert composer.placeholder == (
                Composer.REVIEW_FEEDBACK_PLACEHOLDER if review else Composer.FREEFORM_PLACEHOLDER
            )
            composer.load_text(text)
            await pilot.press("enter")
            await _wait_for_worker_group(app, pilot, group="interaction")
            assert answers[-1] == (
                {"action": "comment", "feedback": text}
                if review
                else {"answers": {"first": ["Yes"], "last": [text]}}
            )
        assert len(answers) == 2


@pytest.mark.parametrize("review", [False, True])
async def test_escape_returns_from_composer_to_reply_options(window_client, tmp_path, review):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Options"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    request = (
        ReviewRequest(
            "Report", "Ready", (ReviewAction("comment", "Comment", feedback=True),)
        ).to_json()
        if review
        else {"question": "Continue?", "options": ["Yes", "No"]}
    )
    pending = PendingInteraction(
        kind="question",
        session_id=sid,
        run_id="run",
        tool_name="Survey",
        tool_call_id="call",
        batch_id="batch",
        attempt=1,
        request=request,
    )
    async with run_ready_app(app) as pilot:
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        panel = app.query_one(ReviewPanel) if review else app.query_one(AskUserPanel)
        composer = app.query_one(Composer)
        await pilot.pause()
        await pilot.press("enter" if review else "3")
        await _wait_until(lambda: composer.has_focus, pilot, description="reply composer")
        assert "Esc back" in visible_label(app.query_one("#review-controls") if review else panel)
        composer.load_text("discard me")
        await pilot.press("escape")
        await _wait_until(
            lambda: panel.has_focus and composer.disabled, pilot, description="reply choices"
        )
        assert not composer.text
        await pilot.press("enter" if review else "3")
        await _wait_until(
            lambda: composer.has_focus and not composer.disabled, pilot, description="new reply"
        )
        if not review:
            panel.focus()
            await pilot.pause()
            await pilot.press("1")
            assert panel.awaiting_freeform and not panel.disabled
            await pilot.press("escape")
            await _wait_until(
                lambda: panel.has_focus and composer.disabled and not panel.awaiting_freeform,
                pilot,
                description="panel escape back",
            )

import json
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Static

from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.sdk.plugins.interactions import ReviewAction, ReviewRequest
from ouro.serialization.input import InputContent
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.terminal.presentation import ContextElement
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
        assert composer.display and not composer.disabled
        assert "Tab" in composer.placeholder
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

        await pilot.press("up")
        assert panel.selected_approved is False

        await pilot.press("down")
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

        composer = app.query_one(Composer)
        assert panel.region.intersection(app.screen.region)
        assert "Deny" in app.export_screenshot()
        assert "Tab" in composer.placeholder
        assert panel.region.bottom == composer.region.y
        regions = panel.region, composer.region
        await pilot.press("tab")
        assert composer.has_focus and regions == (panel.region, composer.region)
        await pilot.press("x")
        for down, up in (("alt+down", "alt+up"), ("pagedown", "pageup")):
            await pilot.press(down)
            assert panel.document.scroll_y > 0
            await pilot.press(up)
            assert panel.document.scroll_y == 0
            assert composer.has_focus and composer.text == "x"
        await pilot.press("escape", "alt+down")
        assert panel.document.scroll_y > 0
        assert panel.selected_approved
        await pilot.press("alt+up")
        assert panel.document.scroll_y == 0

        await pilot.press("up")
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

        await pilot.press("3")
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
            if not review and text == "retry":
                assert composer.text == "first"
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
        regions = panel.region, composer.region
        if not review:
            assert panel.has_focus and not composer.disabled and composer.display
            assert "Other" not in visible_label(panel)
            assert "Tab" in composer.placeholder and "Tab" in visible_label(panel)
            assert panel.region.bottom == composer.region.y
            assert (
                panel.region.x == composer.region.x and panel.region.right == composer.region.right
            )
            await pilot.press("3", "down")
            assert panel.has_focus and "› 2." in visible_label(panel)
        await pilot.press("enter" if review else "tab")
        await _wait_until(lambda: composer.has_focus, pilot, description="reply composer")
        if review:
            assert "Esc back" in visible_label(app.query_one("#review-controls"))
        else:
            assert "Esc/Tab" in composer.placeholder and "Esc/Tab" in visible_label(panel)
            assert regions == (panel.region, composer.region)
        composer.load_text("discard me")
        await pilot.press("escape")
        await _wait_until(
            lambda: panel.has_focus and composer.disabled == review,
            pilot,
            description="reply choices",
        )
        assert not composer.text
        if review:
            await pilot.press("enter")
            await _wait_until(
                lambda: composer.has_focus and not composer.disabled, pilot, description="new reply"
            )
        else:
            assert "› 2." in visible_label(panel) and "Tab" in composer.placeholder
            assert await pilot.click("#composer")
            await pilot.press("x", "tab")
            assert panel.has_focus and not composer.text
            assert "› 2." in visible_label(panel) and regions == (panel.region, composer.region)


async def test_question_custom_replies_follow_each_field_and_restore_the_draft(
    window_client, tmp_path, monkeypatch
):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Questions"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    answers = []

    async def answer(*, interaction, answer):
        answers.append(answer)

    monkeypatch.setattr(app.client.sessions, "answer", answer)
    fields = [
        {"id": "site", "question": "Where?", "options": ["Here", "There"]},
        {"id": "days", "question": "When?", "multi_select": True, "options": ["Mon", "Tue"]},
        {"id": "cost", "question": "Cost?", "multi_select": True, "options": ["Low", "High"]},
    ]
    pending = PendingInteraction(
        "question", "run", "call", "AskUser", sid, "batch", 1, request={"questions": fields}
    )
    async with run_ready_app(app, size=(48, 24)) as pilot:
        composer = app.query_one(Composer)
        panel = app.query_one(AskUserPanel)
        context = ContextElement(label="Source", preview="Existing context")
        composer.load_input(InputContent(text="my"), context_element=context)
        await pilot.press("space", *"draft", "shift+left")
        selection = composer.selection
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        await pilot.pause()
        await pilot.press("tab", "enter", "space", "enter")
        assert composer.has_focus and "Where?" in visible_label(panel) and not answers
        await pilot.press("backspace", "up", "slash", *"new")
        assert composer.text == "/new" and not app.window.surface.command_popup.display
        assert app.workspace.inputs.drafts.draft_for(sid) == "my draft"
        await pilot.press("enter")
        assert not composer.text and panel.has_focus and "When?" in visible_label(panel)
        await pilot.press("left")
        assert "/new" in visible_label(panel)
        await pilot.press("2", "left", "tab", *"home", "enter")
        assert panel.has_focus and "When?" in visible_label(panel)
        regions = panel.region, composer.region
        await pilot.press("1", "down", "space", "tab", "x", "escape")
        assert panel.has_focus and visible_label(panel).count("[x]") == 2
        assert "› 2." in visible_label(panel) and not composer.text
        assert await pilot.click("#composer")
        await pilot.press(*"Wed")
        assert regions == (panel.region, composer.region)
        await pilot.press("enter", "left")
        assert "Wed" in visible_label(panel) and visible_label(panel).count("[x]") == 2
        await pilot.press("right", "tab", "@", *"cost")
        assert composer.text == "@cost" and not composer.attachment_menu_open
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="interaction")
        assert answers == [
            {"answers": {"site": ["home"], "days": ["Mon", "Tue", "Wed"], "cost": ["@cost"]}}
        ]
        assert composer.has_focus and composer.input_text == "my draft"
        assert composer.selection == selection and composer.context_element == context
        composer.undo()
        assert composer.input_text != "my draft" and "@cost" not in composer.text


async def test_free_text_questions_keep_focus_and_clear_between_fields(
    window_client, tmp_path, monkeypatch
):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Form"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    answers = []

    async def answer(*, interaction, answer):
        answers.append(answer)

    monkeypatch.setattr(app.client.sessions, "answer", answer)
    pending = PendingInteraction(
        "question",
        "run",
        "call",
        "Survey",
        sid,
        "batch",
        1,
        request={
            "questions": [
                {"id": "a", "question": "Who?"},
                {"id": "b", "question": "Why?"},
                {"id": "c", "question": "Ready?", "options": ["Yes", "No"]},
            ]
        },
    )
    async with run_ready_app(app) as pilot:
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        await pilot.pause()
        composer = app.query_one(Composer)
        panel = app.query_one(AskUserPanel)
        assert composer.has_focus and "Tab" not in composer.placeholder
        assert "Esc" not in visible_label(panel) and "Other" not in visible_label(panel)
        await pilot.press("a", "tab", "escape")
        assert composer.has_focus and composer.text == "a"
        await pilot.press("enter")
        assert "Why?" in visible_label(panel) and composer.has_focus and not composer.text
        await pilot.press("left")
        assert "Who?" in visible_label(panel) and "Answered: a" in visible_label(panel)
        await pilot.press("right")
        assert "Why?" in visible_label(panel) and composer.has_focus and not composer.text
        await pilot.press("space", "enter")
        assert not answers
        await pilot.press("b", "enter")
        assert panel.has_focus and not composer.text
        await pilot.press("left")
        assert composer.has_focus and "Answered: b" in visible_label(panel)
        await pilot.press("right", "1")
        await _wait_for_worker_group(app, pilot, group="interaction")
        assert answers == [{"answers": {"a": ["a"], "b": ["b"], "c": ["Yes"]}}]


async def test_replacing_first_question_resets_the_viewport(window_client, tmp_path):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Questions"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    prompt = "Details\n" * 40
    first = PendingInteraction(
        "question", "run", "first", "Survey", sid, "batch", 1, request="First?\n" + prompt
    )
    second = replace(first, tool_call_id="second", request="Second?\n" + prompt)
    async with run_ready_app(app) as pilot:
        surface = app.window.surface
        app.state.interaction.pending = first
        app.workspace.interactions.sync_interaction(first)
        await pilot.pause()
        surface.question_view.scroll_end(animate=False)
        await pilot.pause()
        assert surface.question_view.scroll_y > 0

        app.state.interaction.pending = second
        app.workspace.interactions.sync_interaction(second)
        await pilot.pause()
        assert "Second?" in visible_label(surface.questions)
        assert surface.question_view.scroll_y == 0


@pytest.mark.parametrize("focus", ["options", "custom", "text"])
async def test_long_question_pages_without_changing_focus_or_reply(window_client, tmp_path, focus):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Long question"))["meta"][
        "session_id"
    ]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    request = {"question": "Details\n" * 40 + "Continue?"}
    if focus != "text":
        request["options"] = ["Yes", "No"]
    pending = PendingInteraction(
        "question", "run", "call", "Survey", sid, "batch", 1, request=request
    )
    async with run_ready_app(app) as pilot:
        surface = app.window.surface
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        await pilot.pause()
        if focus == "custom":
            await pilot.press("tab")
        if focus != "options":
            await pilot.press(*"reply")
        target = surface.questions if focus == "options" else surface.composer
        for down, up in (("alt+down", "alt+up"), ("pagedown", "pageup")):
            await pilot.press(down)
            assert surface.question_view.scroll_y > 0
            await pilot.press(up)
            assert surface.question_view.scroll_y == 0
            assert target.has_focus
            assert surface.composer.text == ("" if focus == "options" else "reply")
            if focus == "options":
                assert "› 1." in visible_label(surface.questions)


async def test_switch_session_drops_only_the_temporary_question_reply(window_client, tmp_path):
    client = await window_client(tmp_path, configured=True)
    first, second = [
        (await client.request("POST", "/v1/sessions", title=title))["meta"]["session_id"]
        for title in ("First", "Second")
    ]
    app = OuroTuiApp(client=client, resume_session_id=first)
    pending = PendingInteraction(
        "question",
        "run",
        "call",
        "Survey",
        first,
        "batch",
        1,
        request={"question": "Which? " * 18, "options": ["A", "B", "C", "D"]},
    )
    async with run_ready_app(app, size=(40, 12)) as pilot:
        composer = app.query_one(Composer)
        await pilot.press(*"draft", "shift+left")
        selection = composer.selection
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        await pilot.pause()
        assert composer.region.bottom <= app.screen.region.bottom
        await pilot.press("up")
        viewport = app.window.surface.question_view
        offset = viewport.scroll_y
        assert offset > 0
        await pilot.press("tab", "escape")
        assert viewport.scroll_y == offset
        await pilot.press("tab", *"temporary")
        assert composer.has_focus and composer.text == "temporary"
        await app.workspace.sessions.open_session(second)
        await pilot.pause()
        assert not composer.text and not composer.in_temporary_reply
        await app.workspace.sessions.open_session(first)
        await pilot.pause()
        assert composer.text == "draft" and composer.has_focus
        assert composer.selection == selection
        composer.undo()
        assert composer.text != "draft" and "temporary" not in composer.text


async def test_session_approval_runs_next_write_and_can_be_revoked_from_menu(
    window_client, tmp_path
):
    first, second = tmp_path / "first", tmp_path / "second"
    app = OuroTuiApp(client=await window_client(tmp_path, writes(first, second), configured=True))
    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.press(*"write", "enter")
        panel = await _wait_for_tool_approval(app, pilot, tool_call_id="call-0")
        assert "Allow for session" in visible_label(panel.query_one("#interaction-controls"))
        assert json.loads(visible_label(panel.query_one("#approval-json"))) == {
            "path": str(first),
            "content": "first",
        }
        await pilot.press("down", "enter")
        await wait_for_observed_status(pilot, status="completed")
        assert first.read_text() == "first"
        assert second.read_text() == "second"
        await pilot.press("slash", *"approval", "enter")
        options = app.workspace.completion.approval_arguments()
        assert options[-1].display_label == "Revoke ouro.host/tools/Write"
        await pilot.press("down", "down", "down", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        await _wait_until(
            lambda: len(app.workspace.completion.approval_arguments()) == 3,
            pilot,
            description="session permission revoked",
        )
        assert not (
            await app.client.sessions.session_view(app.state.session.session_id)
        ).allowed_tools


async def test_typed_revocation_completes_identity_and_reports_missing_grant(
    window_client, tmp_path
):
    client = await window_client(tmp_path, writes(tmp_path / "first"), configured=True)
    app = OuroTuiApp(client=client)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.press(*"write", "enter")
        await _wait_for_tool_approval(app, pilot, tool_call_id="call-0")
        await pilot.press("2")
        await wait_for_observed_status(pilot, status="completed")
        composer = app.query_one(Composer)
        messages = []
        models = app.workspace.models
        models.nav = replace(models.nav, notify=lambda text, **kwargs: messages.append(text))
        identity = "ouro.host/tools/Write"
        await pilot.press("slash", *"approval revoke", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert "/approval revoke <identity>" in messages[-1]
        await pilot.press("slash", *"approval revoke ")
        assert [item.value for item in app.window.choices.arguments] == ["revoke " + identity]
        assert composer.suggestion == identity
        await pilot.press("z")
        assert not app.window.choices.arguments and not composer.suggestion
        await pilot.press("backspace", *"wr")
        assert composer.suggestion == "ite"
        await pilot.press("backspace", "backspace", *"ouro")
        assert app.window.surface.command_popup.display
        assert composer.suggestion == ".host/tools/Write"
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert messages[-1] == f"Revoked session approval for {identity}"
        await _wait_until(
            lambda: not app.state.session.projection.allowed_tools,
            pilot,
            description="typed session revocation",
        )
        composer.load_command(f"/approval revoke {identity}")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert messages[-1] == f"No session approval for {identity}."


async def test_deny_reason_is_optional_and_only_affects_current_wait(window_client, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    client = await window_client(tmp_path, writes(first, second), configured=True)
    app = OuroTuiApp(client=client)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.press(*"write", "enter")
        panel = await _wait_for_tool_approval(app, pilot, tool_call_id="call-0")
        composer = app.query_one(Composer)
        controls = panel.query_one("#interaction-controls")
        assert "Tab" in visible_label(controls)
        assert panel.region.bottom == composer.region.y
        assert panel.region.x == composer.region.x and panel.region.right == composer.region.right
        regions = panel.region, controls.region, composer.region
        await pilot.press("down", "r")
        assert panel.has_focus and not composer.text
        await pilot.press("tab", "space", "enter")
        assert composer.has_focus and not panel.disabled
        assert "Esc" in composer.placeholder and "Esc" in visible_label(controls)
        assert "Allow for session" in visible_label(controls)
        assert regions == (panel.region, controls.region, composer.region)
        await pilot.press("x", "escape")
        assert panel.has_focus and not composer.text and "Tab" in composer.placeholder
        assert await pilot.click("#composer")
        assert composer.has_focus
        await pilot.press("x", "tab")
        assert panel.has_focus and not composer.text
        assert regions == (panel.region, controls.region, composer.region)
        await pilot.press("tab", *"use reports 123", "enter")
        await _wait_for_tool_approval(app, pilot, tool_call_id="call-1")
        assert not first.exists() and panel.has_focus and not composer.text
        await pilot.press("1")
        await wait_for_observed_status(pilot, status="completed")
        assert second.read_text() == "second"
        data = await client.request("GET", f"/v1/sessions/{app.state.session.session_id}/messages")
        results = [row["content"][0] for row in data["messages"] if row["role"] == "tool_result"]
        assert results[0]["result"]["error"] == "use reports 123"
        assert not results[1]["is_error"]


async def test_approval_reason_is_separate_from_conversation_draft(window_client, tmp_path):
    client = await window_client(tmp_path, configured=True)
    sid = (await client.request("POST", "/v1/sessions", title="Draft"))["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)
    pending = PendingInteraction("approval", "run", "call", "AnyTool", sid, "batch", 1)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        await pilot.press(*"draft", "left")
        selection = composer.selection
        app.state.interaction.pending = pending
        app.workspace.interactions.sync_interaction(pending)
        await pilot.pause()
        assert composer.display and not composer.disabled and not composer.text
        await pilot.click("#composer")
        await pilot.press("up", "slash", *"new")
        assert composer.text == "/new"
        assert not app.workspace.win.surface.command_popup.display
        assert app.workspace.inputs.drafts.draft_for(sid) == "draft"
        app.state.interaction.pending = None
        app.workspace.interactions.sync_interaction(None)
        await pilot.pause()
        assert composer.has_focus and composer.text == "draft"
        assert composer.selection == selection
        composer.undo()
        assert composer.text != "draft" and "/new" not in composer.text


async def test_review_long_child_json_and_ignore_opening_keystrokes(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    args = {"payload": ["row\n" + "数据" * 500, {"last": True}]}
    pending = PendingInteraction(
        "approval",
        "run",
        "call",
        "AnyTool",
        "child",
        "batch",
        1,
        delegation_id="agent",
        arguments=args,
    )
    async with run_ready_app(app, size=(64, 25)) as pilot:
        monkeypatch.setattr("ouro.tui.workspace.interactions.bar.monotonic", lambda: 10)
        panel = app.query_one(InteractionBar)
        panel.show_interaction(pending, pending_count=2)
        panel.focus()
        await pilot.press("enter", "2", "1")
        assert not panel.disabled
        assert "1/2" in visible_label(panel.query_one("#interaction-title"))
        assert "Subagent agent" in visible_label(panel.query_one("#interaction-summary"))
        assert "Allow for session" not in visible_label(panel.query_one("#interaction-controls"))
        assert json.loads(visible_label(panel.query_one("#approval-json"))) == args
        assert panel.document.max_scroll_y > panel.document.size.height
        await pilot.press("pagedown")
        assert panel.document.scroll_y > 0
        await pilot.press("pageup")
        assert panel.document.scroll_y == 0

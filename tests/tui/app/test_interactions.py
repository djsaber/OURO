from pathlib import Path

import pytest
from textual.widgets import Static

from ouro.kernel.ports.provider import StreamChunk
from ouro.sdk.plugins.interactions import PlanConfirmationRequest
from ouro.tui.app import OuroTuiApp
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.plan import PlanConfirmationPanel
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
    return Script([*calls, StreamChunk("done")], reply())


@pytest.mark.asyncio
async def test_approval_panel_selects_with_arrows_and_resumes_run(
    window_client, tmp_path: Path
) -> None:
    target = tmp_path / "approved.txt"
    app = OuroTuiApp(
        client=await window_client(tmp_path, writes(target), configured=True),
        approval_mode="approval",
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
        approval_mode="approval",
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
async def test_parallel_approvals_advance_one_at_a_time_without_stalling(
    window_client, tmp_path: Path
) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    app = OuroTuiApp(
        client=await window_client(tmp_path, writes(first, second), configured=True),
        approval_mode="approval",
    )

    async with run_ready_app(app, size=(100, 36)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("r", "u", "n", "enter")
        await _wait_for_tool_approval(app, pilot, tool_call_id="call-0", pending_count=2)

        assert app.state.session.projection is not None
        assert [
            interaction.tool_call_id
            for interaction in app.state.session.projection.pending_interactions
        ] == ["call-0", "call-1"]
        title = app.query_one("#interaction-title", Static)
        assert visible_label(title).split() == ["APPROVAL", "1/2"]

        await pilot.press("enter")
        await _wait_for_tool_approval(app, pilot, tool_call_id="call-1")

        assert app.state.session.projection.pending_interaction is not None
        assert app.state.session.projection.pending_interaction.tool_call_id == "call-1"
        assert app.query_one(InteractionBar).has_focus is True
        assert visible_label(title).split() == ["APPROVAL", "2/2"]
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
        approval_mode="approval",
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
async def test_plan_confirmation_alt_arrows_page_document_without_moving_options(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    request = PlanConfirmationRequest(
        plan_path=str(tmp_path / "plan.md"),
        plan="# Long plan\n\n" + "\n".join(f"{index}. Verify step {index}." for index in range(30)),
    )

    async with run_ready_app(app, size=(60, 24)) as pilot:
        await pilot.pause()
        panel = app.query_one(PlanConfirmationPanel)
        panel.show_request(request)
        await pilot.pause()

        document = panel.query_one("#plan-confirmation-document")
        assert document.max_scroll_y > 0
        assert panel.selected_action == "accept"

        await pilot.press("alt+down")
        await pilot.pause()
        assert document.scroll_y > 0
        assert panel.selected_action == "accept"

        await pilot.press("alt+up")
        await pilot.pause()
        assert document.scroll_y == 0
        assert panel.selected_action == "accept"

        await pilot.press("down")
        assert panel.selected_action == "revise"

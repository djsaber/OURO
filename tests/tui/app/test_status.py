from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Static

import ouro.tui.workspace.completion as completion
import ouro.tui.workspace.conversation.reasoning as tui_widgets_reasoning
import ouro.tui.workspace.conversation.renderer as conversation_history
import ouro.tui.workspace.conversation.tools as tui_widgets_tools
from ouro.config.models import AvailableModel, ModelReasoningState
from ouro.kernel.context import ContextBudget
from ouro.kernel.reasoning import ReasoningCapability, ReasoningRequest
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import (
    ContextMetrics,
    RuntimeActivitySnapshot,
    RuntimeToolCallActivity,
    SessionContextStatus,
    TuiSystemStatus,
)
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.ui.widgets import ActivityIndicator, StatusLine
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.navigation import SessionNavigationPanel
from ouro.tui.workspace.welcome.components import WelcomeSystem
from tests.tui.helpers import (
    run_ready_app,
    visible_label,
)


async def test_system_and_activity_status_preserve_actionable_labels_on_refresh():
    class StatusApp(App):
        def get_css_variables(self) -> dict[str, str]:
            return {**super().get_css_variables(), **DEFAULT_TUI_THEME.css_variables()}

        def compose(self) -> ComposeResult:
            yield WelcomeSystem(
                TuiSystemStatus(
                    plugin_active_count=1,
                    plugin_total_count=2,
                    plugin_issue_count=1,
                    mcp_total_count=3,
                    mcp_connected_count=1,
                    mcp_connecting_count=1,
                    mcp_failed_count=1,
                )
            )
            yield ActivityIndicator()

    app = StatusApp()
    async with app.run_test():
        welcome = app.query_one(WelcomeSystem)
        indicator = app.query_one(ActivityIndicator)
        indicator.set_approval_mode("auto")
        assert "failed" in welcome._mcp.content.plain
        assert "need attention" in welcome._plugins.content.plain
        for activity, label in (
            ("idle", "Ready"),
            ("completed", "Ready"),
            ("failed", "Failed"),
            ("aborted", "Aborted"),
            ("paused", "Paused"),
            ("recoverable", "Recovery required"),
            ("waiting_approval", "Approval required"),
            ("waiting_model", "Waiting for model"),
        ):
            indicator.set_activity(activity)
            assert label in indicator.content.plain
            indicator.refresh_theme()
            assert label in indicator.content.plain
            assert "auto" in indicator.content.plain


@pytest.mark.asyncio
async def test_tui_context_status_matches_latest_prepared_context_size(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        status_line = app.query_one(StatusLine)
        context_status = SessionContextStatus(
            context_id="ctx_1",
            session_id="session_1",
            run_id="run_1",
            provider_id="anthropic",
            model_id="claude-test",
            prepared_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            metrics=ContextMetrics(
                estimated_input_tokens=48000,
                estimated_fixed_tokens=1000,
                budget=ContextBudget(context_window=256000, max_output_tokens=16000),
            ),
            provider_reported_input_tokens=1000,
            provider_reported_cache_read_tokens=982,
        )
        status_line.set_context(
            context_status.metrics.estimated_input_tokens,
            total=context_status.provider_reported_input_tokens,
            cached=context_status.provider_reported_cache_read_tokens,
        )
        status_line.set_context_budget(120000)

        context_detail = status_line.query_one("#context-detail", Static)
        context = visible_label(context_detail)
        assert "48.0K" in context and "40%" in context
        assert "cached" not in context
        await pilot.pause()
        assert await pilot.click(context_detail, offset=(5, 0))
        expanded = visible_label(context_detail)
        assert all(value in expanded for value in ("48.0K", "40%", "98.2% cached"))
        assert await pilot.click(context_detail, offset=(10, 0))
        assert visible_label(context_detail) == context

        status_line.set_context_budget(60000)
        updated = visible_label(context_detail)
        assert "48.0K" in updated and "80%" in updated

        status_line.set_context(None)
        assert visible_label(context_detail) == ""


@pytest.mark.asyncio
async def test_status_line_shows_model_retry_attempts_after_the_first_attempt(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        first_attempt = RuntimeActivitySnapshot(
            session_id="ses_retry",
            run_id="run_retry",
            status="running",
            activity="waiting_model",
        )
        app.window.sync_activity(first_attempt)
        indicator = app.query_one(ActivityIndicator)

        assert "Waiting for model •" in visible_label(indicator)
        assert "/5" not in visible_label(indicator)

        app.window.sync_activity(replace(first_attempt, model_attempt=2, model_max_attempts=5))
        assert "Waiting for model 2/5" in visible_label(indicator)

        app.window.sync_activity(replace(first_attempt, model_attempt=3, model_max_attempts=5))
        assert "Waiting for model 3/5" in visible_label(indicator)


@pytest.mark.asyncio
async def test_repeated_runtime_activity_skips_unchanged_presentations(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        from tests.tui.helpers import seed_history

        session_id = seed_history(tmp_path, "Live", ())
        await app.workspace.sessions.open_session(session_id)
        activity = RuntimeActivitySnapshot(
            session_id=session_id,
            run_id="run_hot_path",
            status="running",
            activity="streaming_text",
        )
        projection = app.state.session.projection
        assert projection is not None
        projection.activity = activity
        app.window.sync_activity(activity)
        indicator = app.query_one(ActivityIndicator)
        assert indicator._timer is not None
        indicator._timer.stop()
        indicator._timer = None

        def reject_redundant_render() -> None:
            raise AssertionError("unchanged runtime activity triggered presentation work")

        monkeypatch.setattr(
            indicator,
            "_render_indicator",
            reject_redundant_render,
        )
        monkeypatch.setattr(
            app.query_one(StatusLine),
            "_render_context",
            reject_redundant_render,
        )
        monkeypatch.setattr(
            app.query_one(SessionNavigationPanel),
            "_refresh_content",
            reject_redundant_render,
        )
        monkeypatch.setattr(
            app.query_one(Composer),
            "_render_styled_placeholder",
            lambda _parts: reject_redundant_render(),
        )

        app.window.sync_activity(activity)


@pytest.mark.asyncio
async def test_session_animations_only_layout_when_geometry_changes(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        indicator = app.query_one(ActivityIndicator)
        indicator_layouts: list[bool] = []

        def record_indicator_refresh(*_regions: object, **kwargs: object) -> ActivityIndicator:
            indicator_layouts.append(bool(kwargs.get("layout", False)))
            return indicator

        monkeypatch.setattr(indicator, "refresh", record_indicator_refresh)
        indicator._tick()
        assert indicator_layouts == [False]

        await conversation.append_reasoning("Inspecting the render path")
        reasoning = conversation._assistant
        assert reasoning is not None
        if reasoning.reasoning._timer is not None:
            reasoning.reasoning._timer.stop()
            reasoning.reasoning._timer = None
        label = reasoning.reasoning.label
        label_layouts: list[bool] = []

        def record_label_refresh(
            *_regions: object, **kwargs: object
        ) -> tui_widgets_reasoning.ReasoningLabel:
            label_layouts.append(bool(kwargs.get("layout", False)))
            return label

        monkeypatch.setattr(label, "refresh", record_label_refresh)
        label.set_content(
            conversation_history._reasoning_label_text("Thinking", 1.1, expanded=True)
        )
        label_layouts.clear()
        label.set_content(
            conversation_history._reasoning_label_text("Thinking", 1.2, expanded=True)
        )
        assert label_layouts == [False]

        label_layouts.clear()
        label.set_content(
            conversation_history._reasoning_label_text("Thinking", 10.0, expanded=True)
        )
        assert label_layouts == [True]

        await conversation.finish_assistant()
        tool = RuntimeToolCallActivity(
            id="call_animation_layout", name="Read", status="running", index=0
        )
        await conversation.sync_tools((tool,))
        row = conversation.query_one(tui_widgets_tools.ToolActivityRow)
        if row._timer is not None:
            row._timer.stop()
            row._timer = None
        tool_layouts: list[bool] = []

        def record_tool_refresh(
            *_regions: object, **kwargs: object
        ) -> tui_widgets_tools.ToolActivityRow:
            tool_layouts.append(bool(kwargs.get("layout", False)))
            return row

        monkeypatch.setattr(row, "refresh", record_tool_refresh)
        row._tick()
        assert tool_layouts == [False]


@pytest.mark.asyncio
async def test_context_detail_only_layouts_when_its_cell_width_changes(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        status_line = app.query_one(StatusLine)
        status_line.set_context(None)
        detail = status_line.query_one("#context-detail", Static)
        layouts: list[bool] = []

        def record_refresh(*_regions: object, **kwargs: object) -> Static:
            layouts.append(bool(kwargs.get("layout", False)))
            return detail

        monkeypatch.setattr(detail, "refresh", record_refresh)
        metrics = ContextMetrics(
            estimated_input_tokens=48000,
            estimated_fixed_tokens=1000,
            budget=ContextBudget(context_window=128000, max_output_tokens=8000),
        )
        status_line.set_context(metrics.estimated_input_tokens, budget=metrics.input_budget_tokens)
        status_line.set_context(49200, budget=metrics.input_budget_tokens)
        status_line.set_context(None)

        assert layouts == [True, False, True]


@pytest.mark.asyncio
async def test_status_line_projects_arbitrary_session_control_label_first(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        status_line = app.query_one(StatusLine)
        indicator = status_line.query_one(ActivityIndicator)

        status_line.indicator.set_session_controls(("Review Harness",))
        label = visible_label(indicator)
        assert label.index("Review Harness") < label.index("Ready")

        status_line.indicator.set_session_controls(())
        assert "Ready" in visible_label(indicator)
        assert "Review Harness" not in visible_label(indicator)


async def test_live_context_usage_reaches_status_without_reloading(window_client, tmp_path):
    from ouro.kernel.ports.provider import StreamChunk
    from tests.app.support import Script
    from tests.tui.helpers import wait_until

    script = Script(
        [
            StreamChunk("text_delta", "Hello"),
            StreamChunk(
                "done",
                detail={"usage": {"input_tokens": 30, "cache_read_tokens": 10, "output_tokens": 4}},
            ),
        ]
    )
    app = OuroTuiApp(client=await window_client(tmp_path, script, configured=True))
    async with run_ready_app(app) as pilot:
        await pilot.press("h", "i", "enter")
        await wait_until(
            lambda: (
                app.state.session.projection is not None
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="completed request",
        )
        assert len(script.requests) == 1
        assert app.state.session.projection.activity.context_status is not None


@pytest.mark.parametrize(
    ("capability", "effective", "expected"),
    [
        (ReasoningCapability(), ReasoningRequest(), ()),
        (
            ReasoningCapability(
                activation="toggle",
                default=ReasoningRequest(mode="enabled"),
            ),
            ReasoningRequest(mode="enabled"),
            ("enabled", "disabled"),
        ),
        (
            ReasoningCapability(
                activation="toggle",
                supported_efforts=("low", "high"),
                default=ReasoningRequest(mode="enabled", effort="low"),
            ),
            ReasoningRequest(mode="enabled", effort="low"),
            ("disabled", "low", "high"),
        ),
        (
            ReasoningCapability(
                activation="always_on",
                supported_efforts=("low", "high"),
                default=ReasoningRequest(mode="enabled", effort="low"),
            ),
            ReasoningRequest(mode="enabled", effort="low"),
            ("low", "high"),
        ),
        (
            ReasoningCapability(
                activation="always_on",
                default=ReasoningRequest(mode="enabled"),
            ),
            ReasoningRequest(mode="enabled"),
            (),
        ),
    ],
)
def test_thinking_choices_expose_only_distinct_user_configurable_effects(
    capability: ReasoningCapability,
    effective: ReasoningRequest,
    expected: tuple[str, ...],
) -> None:
    state = ModelReasoningState(
        model=AvailableModel(
            key="test/model",
            provider_id="test",
            endpoint_id="model",
            model_id="model",
            reasoning=capability,
        ),
        capability=capability,
        requested=ReasoningRequest(),
        effective=effective,
    )

    arguments = completion._reasoning_arguments(state)

    assert tuple(argument.value for argument in arguments) == expected
    labels = {"enabled": "On", "disabled": "Off", "low": "Low", "high": "High"}
    assert tuple(argument.display_label for argument in arguments) == tuple(
        labels[value] for value in expected
    )


@pytest.mark.asyncio
async def test_status_line_hides_thinking_level_when_reasoning_unsupported(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        indicator = app.query_one(ActivityIndicator)
        assert indicator._reasoning is None

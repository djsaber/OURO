import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from textual.widgets import Static

import ouro.tui.workspace.history_flow as history_flow
from ouro.kernel.context import ContextBudget
from ouro.kernel.message import MessageMeta, MessageRecord, MessageRole
from ouro.kernel.message import MessageRecord as StoredMessage
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.run import RunCheckpoint, RunRecord
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import CompactionRecord
from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
from ouro.tui.runtime.status import project_run_presentation
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TUI_THEMES
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import ActivityIndicator, StatusLine
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.history_models import CompactionPresentation, TranscriptEntry
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.view import ConversationView
from tests.app.support import ModelStub
from tests.tui.helpers import (
    current_menu,
    run_ready_app,
    seed_history,
    visible_label,
    wait_for_events,
    wait_for_history_render,
    wait_for_menu_action,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
async def test_assistant_history_restores_reasoning_separately(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    reasoning_text = (
        'Prior reasoning with [data-theme=" remains plain text across wrapping. '
        + "wrapped reasoning " * 8
    )
    message = MessageRecord(
        message_id="message-1",
        created_at=datetime.now(UTC),
        role="assistant",
        content="Final answer",
        seq=1,
        reasoning_text=reasoning_text,
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.set_reasoning_expanded(True)
        await conversation.load_transcript(project_transcript_entries((message,)))
        await wait_for_history_render(pilot)

        history = app.query_one(ConversationHistory)
        assert len(history.entries) == 2
        thought, answer = history.entries
        assert thought.kind == "assistant"
        assert thought.reasoning == reasoning_text
        assert answer.kind == "assistant"
        assert answer.text == "Final answer"
        rendered_lines = history.rendered_text.splitlines()
        thought_line = next(
            index for index, line in enumerate(rendered_lines) if line.strip() == "- Thought"
        )
        answer_line = next(
            index for index, line in enumerate(rendered_lines) if line.strip() == "Final answer"
        )
        reasoning_lines = [
            line for line in rendered_lines[thought_line + 1 : answer_line] if line.strip()
        ]
        assert len(reasoning_lines) > 1
        assert not app.query_one(AssistantTurn).display


@pytest.mark.asyncio
@pytest.mark.parametrize("collapse_traces", [True, False])
async def test_history_restores_each_model_call_timing_with_one_run_summary(
    window_client,
    tmp_path: Path,
    collapse_traces: bool,
) -> None:
    TuiPreferencesStore(tmp_path, themes=TUI_THEMES).save(
        TuiPreferences(collapse_traces=collapse_traces)
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    started_at = datetime(2026, 8, 11, tzinfo=UTC)
    run = RunRecord(
        session_id="ses_multi_model",
        run_id="run_multi_model",
        status="completed",
        created_at=started_at,
        updated_at=started_at + timedelta(seconds=3),
        history_epoch=0,
        checkpoint=RunCheckpoint(**{"model_id": "provider-model"}),
    )
    messages = tuple(
        MessageRecord(
            message_id=f"message-{index}",
            created_at=datetime.now(UTC),
            run_id=run.run_id,
            role="assistant",
            content=f"Answer {index}",
            seq=index + 1,
            reasoning_text=f"Thought {index}",
            meta=MessageMeta(
                model_response={
                    "provider_id": "supplier",
                    "endpoint_id": "chat-endpoint",
                    "model_id": "provider-model",
                    "started_at": (started_at + timedelta(seconds=index)).isoformat(),
                    "reasoning_ended_at": (
                        started_at + timedelta(seconds=index, milliseconds=500)
                    ).isoformat(),
                }
            ),
        )
        for index in (0, 1)
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        presentation = project_run_presentation(run, messages)
        await conversation.load_transcript(
            project_transcript_entries(messages, runs=(presentation,))
        )

        history = conversation.query_one(ConversationHistory)
        await wait_for_history_render(pilot)
        thoughts = [
            entry for entry in history.entries if entry.kind == "assistant" and entry.reasoning
        ]
        summaries = [entry for entry in history.entries if entry.kind == "run"]
        assert [entry.reasoning_seconds for entry in thoughts] == [0.5, 0.5]
        assert len(summaries) == 1
        assert summaries[0].run == presentation
        assert presentation.model == "provider-model"
        assert presentation.duration_seconds == 3
        assert history.rendered_text.count("+ Thought • 500ms") == (1 if collapse_traces else 2)
        assert ("Answer 0" in history.rendered_text) is (not collapse_traces)
        assert "Answer 1" in history.rendered_text
        if collapse_traces:
            await history.toggle_trace(history.entries.index(summaries[0]))
        assert history.rendered_text.count("+ Thought • 500ms") == 2
        assert "Answer 0" in history.rendered_text
        assert "provider-model" in history.rendered_text
        assert "chat-endpoint" not in history.rendered_text
        assert "3.0s" in history.rendered_text


@pytest.mark.asyncio
async def test_history_loads_failed_run_summary_with_failure_semantics(
    window_client, tmp_path: Path
) -> None:
    started_at = datetime(2026, 8, 11, tzinfo=UTC)
    run = RunRecord(
        session_id="ses_failed_run",
        run_id="run_failed",
        status="terminated",
        error="provider returned an empty assistant message",
        created_at=started_at,
        updated_at=started_at + timedelta(seconds=316.4),
        history_epoch=0,
        checkpoint=RunCheckpoint(**{"model_id": "deepseek-v4-flash"}),
        termination_reason="failed",
    )
    message = MessageRecord(
        message_id="message-1",
        created_at=datetime.now(UTC),
        run_id=run.run_id,
        role="assistant",
        content="Partial answer",
        seq=1,
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(
            project_transcript_entries(
                (message,), runs=(project_run_presentation(run, (message,)),)
            )
        )
        await wait_for_history_render(pilot)

        history = conversation.query_one(ConversationHistory)
        summary = next(entry for entry in history.entries if entry.kind == "run")
        assert summary.run is not None
        assert summary.run.status == "failed"
        assert (
            f"{DEFAULT_TUI_THEME.brand_mark} deepseek-v4-flash"
            f"{DEFAULT_TUI_THEME.section_separator}5m 16.4s"
            f"{DEFAULT_TUI_THEME.section_separator}provider returned an empty assistant message"
        ) in history.rendered_text
        assert f"{DEFAULT_TUI_THEME.section_separator}failed" not in history.rendered_text


@pytest.mark.asyncio
async def test_reloaded_history_renders_identically_to_streamed_output(
    window_client,
    tmp_path: Path,
) -> None:
    answer = (
        "Here is the plan:\n\n- step one\n- step two\n\n## Details\n\n"
        "```python\nx = 1\n```\n\n| col | val |\n| --- | --- |\n| a | 1 |\n\n"
        "> quoted\n\nSetext Title\n============\n\nFinal paragraph.\n"
    )
    fragments = answer.split("\n\n")
    question = MessageRecord(
        message_id="message-1",
        role="user",
        content="Question",
        created_at=datetime(2025, 1, 1, 12, 34, tzinfo=UTC),
        seq=1,
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 40)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(
            project_transcript_entries(
                (question,),
                show_harness_messages=app.state.display.preferences.show_harness_messages,
            )
        )
        for index, fragment in enumerate(fragments):
            separator = "\n\n" if index < len(fragments) - 1 else ""
            await conversation.append_assistant(fragment + separator)
            await pilot.pause()
        await conversation.finish_assistant()
        await wait_for_history_render(pilot)
        streamed = conversation.query_one(ConversationHistory).rendered_text
        assert "step one" in streamed
        assert "Setext Title" in streamed
        assert "Final paragraph." in streamed

        messages = (
            question,
            MessageRecord(
                message_id="message-2",
                created_at=datetime.now(UTC),
                role="assistant",
                content=answer,
                run_id="run_consistency",
                seq=2,
            ),
        )
        await conversation.load_transcript(project_transcript_entries(messages))
        await wait_for_history_render(pilot)
        reloaded = conversation.query_one(ConversationHistory).rendered_text

        assert reloaded == streamed


@pytest.mark.asyncio
async def test_history_batch_mount_preserves_dialogue_order(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    messages = tuple(
        MessageRecord(
            message_id=text,
            created_at=datetime.now(UTC),
            role=cast(MessageRole, role),
            content=text,
            seq=index + 1,
        )
        for index, (role, text) in enumerate(
            (
                ("user", "First question"),
                ("assistant", "First answer"),
                ("user", "Second question"),
                ("assistant", "Second answer"),
            )
        )
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(messages))
        await pilot.pause()

        history = conversation.query_one(ConversationHistory)
        transcript = [(entry.kind, entry.text) for entry in history.entries]
        assert transcript == [
            ("user", "First question"),
            ("assistant", "First answer"),
            ("user", "Second question"),
            ("assistant", "Second answer"),
        ]
        assert not conversation.query_one(AssistantTurn).display


@pytest.mark.asyncio
async def test_history_restores_compaction_boundaries_in_chronological_order(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    messages = (
        replace(
            MessageRecord(
                message_id="message-1",
                created_at=datetime.now(UTC),
                role="user",
                content="First question",
                seq=1,
            ),
            created_at=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        ),
        replace(
            MessageRecord(
                message_id="message-2",
                created_at=datetime.now(UTC),
                role="assistant",
                content="First answer",
                seq=2,
            ),
            created_at=datetime(2026, 1, 1, 10, 2, tzinfo=UTC),
        ),
        replace(
            MessageRecord(
                message_id="message-3",
                created_at=datetime.now(UTC),
                role="user",
                content="Second question",
                seq=3,
            ),
            created_at=datetime(2026, 1, 1, 10, 4, tzinfo=UTC),
        ),
    )
    compactions = (
        CompactionRecord(
            compaction_id="first",
            covered_message_count=1,
            estimated_tokens_before=800,
            duration_seconds=3425.4,
            through_message_id=messages[0].message_id,
            metrics_after={"estimated_input_tokens": 300},
        ),
        CompactionRecord(
            compaction_id="second",
            covered_message_count=2,
            estimated_tokens_before=1500,
            duration_seconds=5.4,
            through_message_id=messages[1].message_id,
            metrics_after={"estimated_input_tokens": 500},
        ),
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(messages, compactions))
        await wait_for_history_render(pilot)

        history = conversation.query_one(ConversationHistory)
        assert [(entry.kind, entry.compaction) for entry in history.entries] == [
            ("user", None),
            ("compaction", CompactionPresentation(1, 500, 3_425.4, compactions[0].compaction_id)),
            ("assistant", None),
            ("compaction", CompactionPresentation(2, 1_000, 5.4, compactions[1].compaction_id)),
            ("user", None),
        ]
        assert (
            f"{DEFAULT_TUI_THEME.brand_mark} Context compacted"
            f"{DEFAULT_TUI_THEME.section_separator}1 message"
            f"{DEFAULT_TUI_THEME.section_separator}500 tokens"
            f"{DEFAULT_TUI_THEME.section_separator}57m 05.4s"
        ) in history.rendered_text

        hidden = replace(messages[0], role="harness")
        await conversation.load_transcript(
            project_transcript_entries((hidden, *messages[1:]), compactions)
        )
        assert [entry.kind for entry in history.entries] == [
            "compaction",
            "assistant",
            "compaction",
            "user",
        ]

        invalid = replace(compactions[0], through_message_id="msg_missing")
        with pytest.raises(ValueError, match="references missing history boundary"):
            await conversation.load_transcript(project_transcript_entries(messages, (invalid,)))


@pytest.mark.asyncio
async def test_compaction_completion_updates_context_and_transcript_without_next_request(
    window_client,
    tmp_path: Path,
) -> None:

    class Summary(ModelStub):
        context_budget = ContextBudget(100000, 1000)

        async def stream(self, request):
            yield ProviderStreamEvent("text_delta", text="<summary>The first exchange.</summary>")
            yield ProviderStreamEvent("done")

    history = tuple(
        StoredMessage(cast(MessageRole, role), text)
        for role, text in (
            ("user", "First question. " * 64),
            ("assistant", "First answer. " * 64),
            ("user", "Keep this question."),
            ("assistant", "Keep this answer."),
        )
    )
    sid = seed_history(tmp_path, "Compaction", history)
    client = await window_client(tmp_path, provider=Summary())
    app = OuroTuiApp(client=client, resume_session_id=sid)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        result = await client.request("POST", f"/v1/sessions/{sid}/compact")
        assert result["run"]["status"] == "completed", result
        record = result["compaction"]
        transcript = app.query_one(ConversationHistory)
        await _wait_until(
            lambda: any(entry.compaction for entry in transcript.entries),
            pilot,
            description="completed compaction in the transcript",
        )
        [entry] = [entry for entry in transcript.entries if entry.compaction]
        tokens = record["metrics_after"]["estimated_input_tokens"]
        saved = record["estimated_tokens_before"] - tokens
        assert saved > 0
        assert entry.compaction == CompactionPresentation(
            compaction_id=record["compaction_id"],
            covered_message_count=record["covered_message_count"],
            tokens_reduced=saved,
            duration_seconds=record["duration_seconds"],
        )
        await transcript.wait_until_rendered()
        assert "Context compacted" in transcript.rendered_text
        assert f"{saved} tokens" in transcript.rendered_text
        assert app.state.session.projection is not None
        assert app.state.session.projection.activity.effective_context_metrics is not None
        assert (
            app.state.session.projection.activity.effective_context_metrics.estimated_input_tokens
            == tokens
        )
        from ouro.tui.terminal.presentation import format_compact_count

        assert format_compact_count(tokens) in visible_label(
            app.query_one("#context-detail", Static)
        )


@pytest.mark.asyncio
async def test_long_transcript_preserves_questions_answers_and_reasoning(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    messages = tuple(
        MessageRecord(
            message_id=f"message-{index}",
            created_at=datetime.now(UTC),
            role="user" if index % 2 == 0 else "assistant",
            content=f"Message {index}",
            seq=index + 1,
            reasoning_text=f"Reasoning {index}" if index % 2 else "",
        )
        for index in range(400)
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(messages))
        await pilot.pause()

        history = conversation.query_one(ConversationHistory)
        await history.wait_until_rendered()
        assert "Message 0" in history.rendered_text
        assert "Message 399" in history.rendered_text
        await conversation.set_reasoning_expanded(True)
        await history.wait_until_rendered()
        assert "Reasoning 399" in history.rendered_text


@pytest.mark.asyncio
async def test_history_projection_does_not_block_the_event_loop(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = seed_history(
        tmp_path, "Long session", (StoredMessage("assistant", "Projected in a worker " * 4096),)
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app) as pilot:
        entered, release = threading.Event(), threading.Event()
        project = history_flow.project_transcript_entries
        ui_thread = threading.get_ident()

        def blocking_projection(*args, **kwargs):
            assert threading.get_ident() != ui_thread
            entered.set()
            release.wait()
            return project(*args, **kwargs)

        monkeypatch.setattr(history_flow, "project_transcript_entries", blocking_projection)
        loading = asyncio.create_task(app.workspace.sessions.open_session(sid))
        try:
            assert await asyncio.to_thread(entered.wait, 15)
            assert not loading.done()
        finally:
            release.set()
            await loading
        await wait_for_history_render(pilot)
        assert "Projected in a worker" in app.query_one(ConversationHistory).rendered_text


@pytest.mark.asyncio
async def test_completed_live_turns_leave_no_duplicate_or_stale_reply(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(
            tuple(
                entry
                for index in range(100)
                for entry in (
                    TranscriptEntry(kind="user", text=f"Question {index}"),
                    TranscriptEntry(kind="assistant", text=f"Answer {index}"),
                )
            )
        )
        await pilot.pause()

        history = conversation.query_one(ConversationHistory)
        await history.wait_until_rendered()
        assert history.rendered_text.count("Question 99") == 1
        assert history.rendered_text.count("Answer 99") == 1
        turn = conversation.query_one(AssistantTurn)
        assert not turn.display
        assert not turn.source
        assert not turn.reasoning.text


@pytest.mark.asyncio
async def test_submitted_response_appears_once_in_the_transcript(
    window_client, tmp_path: Path
) -> None:
    class Answer(ModelStub):
        async def stream(self, request):
            yield ProviderStreamEvent("text_delta", text="Observed response")
            yield ProviderStreamEvent("done")

    app = OuroTuiApp(client=await window_client(tmp_path, provider=Answer(), configured=True))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.click("#composer")
        await pilot.press("h", "e", "l", "l", "o", "enter")
        history = app.query_one(ConversationHistory)
        await _wait_until(
            lambda: any(entry.run and entry.run.status == "completed" for entry in history.entries),
            pilot,
            description="completed run in the transcript",
        )

        assert [entry.text for entry in history.entries if entry.kind == "assistant"] == [
            "Observed response"
        ]


@pytest.mark.asyncio
async def test_session_picker_closes_modal_before_rendering_selected_history(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = seed_history(
        tmp_path, "Readable session", (StoredMessage("user", "Persisted user message"),)
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+o")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
        session_menu = current_menu(app)

        loading, release = asyncio.Event(), asyncio.Event()
        prepare = app.client.observe_session

        async def held_selection(session_id, **kwargs):
            loading.set()
            await release.wait()
            return await prepare(session_id, **kwargs)

        monkeypatch.setattr(app.client, "observe_session", held_selection)
        try:
            await pilot.press("enter")
            await wait_for_events(loading, pilot=pilot, description="selected Session loading")
            assert session_menu not in app.screen_stack
            assert app.client.selection.session_id is None
            assert app.query_one(ConversationHistory).buffer.user_turns == ()
        finally:
            release.set()
            await wait_for_menu_action(pilot, session_menu)

        assert app.client.selection.session_id == sid
        assert app.query_one(ConversationHistory).buffer.user_turns == ("Persisted user message",)


@pytest.mark.asyncio
async def test_session_picker_restores_history_after_returning_to_welcome(
    window_client,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "reusable-workspace"
    workspace.mkdir()
    sid = seed_history(
        tmp_path,
        "Reusable session",
        (StoredMessage("user", "Persisted user message"),),
        workspace=workspace,
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+o")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
        session_menu = current_menu(app)
        await pilot.press("enter")
        await wait_for_menu_action(pilot, session_menu)
        assert app.client.selection.session_id == sid
        assert app.query_one(ConversationHistory).buffer.user_turns == ("Persisted user message",)
        assert app.state.session.workspace == str(workspace.resolve())

        await pilot.press("ctrl+n")
        await _wait_for_worker_group(app, pilot, group="navigation")
        assert app.query_one(ConversationView).showing_welcome
        assert app.client.selection.workspace == str(workspace.resolve())
        assert app.state.session.workspace == str(workspace.resolve())
        await pilot.press("ctrl+o")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
        session_menu = current_menu(app)
        await pilot.press("enter")
        await wait_for_menu_action(pilot, session_menu)
        assert app.client.selection.session_id == sid
        await wait_for_history_render(pilot)

        history = app.query_one(ConversationHistory)
        assert history.buffer.user_turns == ("Persisted user message",)
        assert "Persisted user message" in history.rendered_text
        assert app.state.session.workspace == str(workspace.resolve())


@pytest.mark.asyncio
async def test_session_load_projects_loading_activity_until_history_is_ready(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = seed_history(tmp_path, "Long session", ())
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        load_started = asyncio.Event()
        release_load = asyncio.Event()
        load_session = app.client.observe_session

        async def slow_load(session_id: str):
            load_started.set()
            await release_load.wait()
            return await load_session(session_id)

        monkeypatch.setattr(app.client, "observe_session", slow_load)
        loading = asyncio.create_task(app.workspace.sessions.open_session(sid))
        await asyncio.wait_for(load_started.wait(), timeout=1)
        await pilot.pause()

        indicator = app.query_one(StatusLine).query_one(ActivityIndicator)
        assert "Loading session" in visible_label(indicator)

        release_load.set()
        await asyncio.wait_for(loading, timeout=2)
        await pilot.pause()
        assert "Ready" in visible_label(indicator)


@pytest.mark.asyncio
async def test_workspace_history_records_startup_directory_and_keeps_twenty(
    window_client,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    previous = tuple(f"C:/workspace/{index}" for index in range(20))
    preferences.save(TuiPreferences(recent_workspaces=previous))
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        stored = preferences.load().recent_workspaces
        assert stored == (str(tmp_path.resolve()), *previous[:19])


@pytest.mark.asyncio
async def test_workspace_clear_argument_forgets_saved_history_without_changing_workspace(
    window_client,
    tmp_path: Path,
) -> None:
    historical = tmp_path / "historical"
    historical.mkdir()
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    preferences.save(TuiPreferences(recent_workspaces=(str(historical.resolve()),)))
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32), notifications=True) as pilot:
        await pilot.pause()
        active_workspace = app.state.session.workspace
        composer = app.query_one(Composer)
        composer.load_text("/workspace clear")
        composer.move_cursor((0, len(composer.document.lines[0])))
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="composer-command", timeout=15)

        assert preferences.load().recent_workspaces == ()
        assert app.state.session.workspace == active_workspace
        assert "Cleared your recent workspace list." in {
            visible_label(toast)
            for toast in app.screen.query_one("#textual-toastrack").query("Toast")
        }


async def test_manual_compaction_survives_live_refresh_and_late_failure_after_switch(
    window_client, tmp_path, monkeypatch
):
    first = seed_history(tmp_path, "First", ())
    second = seed_history(tmp_path, "Second", ())
    client = await window_client(tmp_path, configured=True)
    app = OuroTuiApp(client=client, resume_session_id=first)
    started, release = asyncio.Event(), asyncio.Event()

    async def pending():
        started.set()
        await release.wait()
        raise ValueError("failed on previous session")

    monkeypatch.setattr(app.client.sessions, "compact", pending)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        indicator = app.query_one(ActivityIndicator)
        task = asyncio.create_task(app.workspace.commands.compact_session())
        try:
            await asyncio.wait_for(started.wait(), 3)
            await client.request(
                "POST", f"/v1/sessions/{first}/inputs", payload={"text": "External input"}
            )
            await _wait_until(
                lambda: "External input" in app.query_one(ConversationHistory).rendered_text,
                pilot,
                description="live conversation refresh",
            )
            assert composer.disabled and "Compacting context" in visible_label(indicator)
            await app.workspace.sessions.open_session(second)
            await _wait_until(
                lambda: not composer.disabled and "Ready" in visible_label(indicator),
                pilot,
                description="second conversation ready",
            )
            app.screen.set_focus(None)
            release.set()
            await task
            assert "Ready" in visible_label(indicator) and not composer.has_focus
        finally:
            release.set()
            await task


def test_preferences_expand_home_relative_to_user(monkeypatch, tmp_path):
    monkeypatch.setenv("OURO_HOME", "~/project-home")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert (
        TuiPreferencesStore(themes=TUI_THEMES).path
        == tmp_path / "project-home" / "config" / "tui.json"
    )

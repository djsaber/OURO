import asyncio
from pathlib import Path

import pytest
from textual.content import Content

from ouro.serialization.input import InputContent
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.widgets import StatusLine
from ouro.tui.workspace.composer import draft_persistence
from ouro.tui.workspace.composer.drafts import TuiInputDrafts, TuiInputDraftStore
from ouro.tui.workspace.composer.input import (
    COMPOSER_MAX_HEIGHT,
    COMPOSER_MIN_HEIGHT,
    COMPOSER_TEXT_MAX_HEIGHT,
    Composer,
)
from ouro.tui.workspace.composer.popup import COMMAND_POPUP_MAX_HEIGHT, CommandPopup
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.interactions.approval import INTERACTION_PANEL_MAX_HEIGHT
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.navigation import SessionNavigationPanel
from tests.tui.app.providers import BlockingStreamProvider
from tests.tui.app.test_navigation import _scrollable_messages
from tests.tui.helpers import (
    _wait_for_active_session,
    resize_terminal,
    run_conversation,
    run_ready_app,
    wait_for_history_render,
    wait_for_workers,
)
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
async def test_composer_placeholder_tracks_active_run(window_client, tmp_path: Path) -> None:
    provider = BlockingStreamProvider()
    app = OuroTuiApp(client=await window_client(tmp_path, wire=provider, configured=True))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        assert composer.placeholder == Composer.DEFAULT_PLACEHOLDER

        await pilot.click("#composer")
        try:
            await pilot.press(*"stream", "enter")
            await _wait_until(
                lambda: (
                    provider.first_chunk_sent.is_set()
                    and isinstance(composer.placeholder, Content)
                    and composer.placeholder.plain == Composer.ACTIVE_RUN_PLACEHOLDER
                ),
                pilot,
                description="active-run composer placeholder",
            )
        finally:
            provider.release.set()
        await _wait_for_worker_group(app, pilot, group="run")
        await _wait_until(
            lambda: (
                app.state.session.projection is not None
                and app.state.session.projection.activity.status == "completed"
                and composer.placeholder == Composer.DEFAULT_PLACEHOLDER
            ),
            pilot,
            description="completed streamed run with settled TUI events",
        )

        assert app.state.session.projection is not None
        assert app.state.session.projection.activity.status == "completed"


@pytest.mark.asyncio
async def test_conversation_shortcuts_navigate_while_composer_is_focused(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 12)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries(_scrollable_messages()))
        await wait_for_history_render(pilot)
        composer = app.query_one(Composer)
        composer.load_text("draft")
        composer.focus()
        await pilot.pause()
        assert conversation.scroll_y == conversation.max_scroll_y

        await pilot.press("alt+home")
        await pilot.pause()
        assert conversation.scroll_y == 0

        await pilot.press("alt+end")
        await pilot.pause()
        assert conversation.scroll_y == conversation.max_scroll_y
        assert composer.text == "draft"
        composer.move_cursor(composer.document.end)
        await pilot.press("ctrl+left")
        assert composer.cursor_location == (0, 0)
        await pilot.press("ctrl+right")
        assert composer.cursor_location == (0, len("draft"))
        assert conversation.scroll_y == conversation.max_scroll_y


@pytest.mark.asyncio
async def test_composer_uses_ctrl_enter_for_newline(window_client, tmp_path: Path) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        await pilot.press("question_mark", "ctrl+enter", "b", "ctrl+j", "c")

        composer = app.query_one(Composer)
        assert composer.text == "?\nb\nc"
        await pilot.press("ctrl+a", "ctrl+enter")
        assert composer.text == "\n"


@pytest.mark.asyncio
async def test_composer_grows_with_its_document_between_one_and_three_text_rows(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.click("#composer")
        composer = app.query_one(Composer)
        status = app.query_one(StatusLine)

        assert composer.outer_size.height == COMPOSER_MIN_HEIGHT
        assert composer.size.height == 1
        await pilot.press("a")
        await pilot.pause()
        assert composer.outer_size.height == COMPOSER_MIN_HEIGHT

        for text_rows in (2, 3):
            await pilot.press("ctrl+enter", "a")
            await pilot.pause()
            assert composer.size.height == text_rows
            assert composer.region.bottom <= status.region.y

        await pilot.press("ctrl+enter", "a")
        await pilot.pause()
        assert composer.text.count("\n") == 3
        assert composer.size.height == COMPOSER_TEXT_MAX_HEIGHT
        assert composer.outer_size.height == COMPOSER_MAX_HEIGHT
        assert composer.virtual_size.height == 4
        assert composer.cursor_screen_offset.y == composer.content_region.bottom - 1

        composer.load_text("")
        await pilot.pause()
        assert composer.outer_size.height == COMPOSER_MIN_HEIGHT
        assert composer.region.bottom <= status.region.y


@pytest.mark.asyncio
async def test_composer_growth_is_driven_by_soft_wrapped_width(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        composer.load_text("w " * 30)
        await pilot.pause()
        assert composer.outer_size.height == COMPOSER_MIN_HEIGHT

        await resize_terminal(pilot, 30, 32)
        await pilot.pause()
        assert composer.size.height > 1
        assert composer.outer_size.height <= COMPOSER_MAX_HEIGHT
        assert composer.region.bottom <= app.query_one(StatusLine).region.y


@pytest.mark.asyncio
async def test_growing_composer_rebounds_adjacent_panels_and_conversation(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 15)) as pilot:
        await pilot.pause()
        app.window.apply_welcome_mode(False)
        await pilot.pause()
        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        interaction_bar = app.query_one(InteractionBar)
        conversation = app.query_one(ConversationView)

        def bounds() -> tuple[int, int, int]:
            popup_height = popup.styles.max_height
            bar_height = interaction_bar.styles.max_height
            assert popup_height is not None and popup_height.cells is not None
            assert bar_height is not None and bar_height.cells is not None
            return popup_height.cells, bar_height.cells, conversation.region.height

        popup_before, interaction_before, conversation_before = bounds()
        assert popup_before < COMMAND_POPUP_MAX_HEIGHT
        assert interaction_before < INTERACTION_PANEL_MAX_HEIGHT

        composer.load_text("a\nb\nc")
        await pilot.pause()
        assert composer.outer_size.height == COMPOSER_MAX_HEIGHT

        popup_after, interaction_after, conversation_after = bounds()
        grown = COMPOSER_MAX_HEIGHT - COMPOSER_MIN_HEIGHT
        assert popup_after == popup_before - grown
        assert interaction_after == interaction_before - grown
        assert conversation_after == conversation_before - grown
        navigation = app.query_one(SessionNavigationPanel)
        assert conversation.region.bottom <= navigation.region.y
        assert navigation.region.bottom <= composer.region.y

        composer.load_text("")
        await pilot.pause()
        assert bounds() == (popup_before, interaction_before, conversation_before)


async def test_startup_discards_deleted_session_drafts_before_pending_recovery(
    window_client, tmp_path
):
    from ouro.cli.main import main

    client = await window_client(tmp_path, configured=True)
    live = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
    removed = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
    drafts, _ = TuiInputDrafts().begin_submission(
        InputContent(text="pending only"), session_id="ses_missing", workspace=None
    )
    drafts, _ = drafts.begin_submission(
        InputContent(text="deleted submission"), session_id=removed, workspace=None
    )
    drafts, _ = drafts.begin_submission(InputContent(text="retry"), session_id=live, workspace=None)
    drafts, _ = drafts.begin_submission(
        InputContent(text="first prompt"), session_id=None, workspace=None
    )
    store = TuiInputDraftStore(tmp_path)
    store.save(drafts.remember(removed, "deleted draft").remember("ses_gone", "draft only"))
    assert (
        await asyncio.to_thread(
            main, ["session", "remove", removed, "--home", str(tmp_path), "--force"]
        )
        == 0
    )

    app = OuroTuiApp(client=client)
    async with run_ready_app(app):
        assert app.query_one(Composer).text == "first prompt"
        assert not app.workspace.inputs.drafts.pending
        assert [(d.session_id, d.text) for d in app.workspace.inputs.drafts.sessions] == [
            (live, "retry")
        ]
    saved = store.load()
    assert not saved.pending and saved.draft_for(None) == "first prompt"
    assert [(d.session_id, d.text) for d in saved.sessions] == [(live, "retry")]


@pytest.mark.asyncio
async def test_input_drafts_restore_per_surface_across_tui_restarts(
    window_client, tmp_path: Path
) -> None:
    client = await window_client(tmp_path, configured=True)
    first = await run_conversation(
        client, "First message", session_id="ses_first_draft", title="First"
    )
    second = await run_conversation(
        client, "Second message", session_id="ses_second_draft", title="Second"
    )

    draft_store = TuiInputDraftStore(tmp_path)
    seeded = (
        TuiInputDrafts()
        .remember(None, "welcome seed")
        .remember(first, "first seed")
        .remember(second, "second seed")
    )
    draft_store.save(seeded)

    app = OuroTuiApp(client=client)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        assert composer.text == "welcome seed"
        await app.workspace.models.set_approval_mode("full_auto")
        await app.workspace.models.set_unattended("on")
        model_key = await app.client.selected_model_key()
        assert model_key is not None
        await app.workspace.models.select_model(model_key)
        configuration = app.client.draft_configuration

        composer.load_text("welcome edited")
        await _wait_until(
            lambda: draft_store.load().draft_for(None) == "welcome edited",
            pilot,
            description="persisted welcome draft edit",
        )

        await app.workspace.sessions.open_session(first)
        await pilot.pause()
        assert composer.text == "first seed"
        assert await app.client.session_approval_mode() == "ask"
        assert await app.client.session_unattended() is False
        composer.load_text("first edited")
        await _wait_until(
            lambda: draft_store.load().draft_for(first) == "first edited",
            pilot,
            description="persisted first Session draft edit",
        )

        await app.workspace.sessions.open_session(second)
        await pilot.pause()
        assert composer.text == "second seed"
        composer.load_text("second edited")
        await _wait_until(
            lambda: draft_store.load().draft_for(second) == "second edited",
            pilot,
            description="persisted second Session draft edit",
        )

        await app.workspace.sessions.open_session(first)
        await pilot.pause()
        assert composer.text == "first edited"
        await app.workspace.sessions.new_session()
        await pilot.pause()
        assert composer.text == "welcome edited"
        assert app.client.draft_configuration == configuration

    restarted = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(restarted, size=(100, 32)) as pilot:
        await pilot.pause()
        composer = restarted.query_one(Composer)
        assert composer.text == "welcome edited"
        assert restarted.client.draft_configuration == configuration

        await restarted.workspace.sessions.open_session(first)
        await pilot.pause()
        assert composer.text == "first edited"
        composer.clear()
        await _wait_until(
            lambda: draft_store.load().draft_for(first) == "",
            pilot,
            description="removed first Session draft after editing it empty",
        )

        await restarted.workspace.sessions.open_session(second)
        await pilot.pause()
        assert composer.text == "second edited"
        await pilot.press("enter")
        await _wait_for_worker_group(restarted, pilot, group="run")
        await _wait_until(
            lambda: not (saved := draft_store.load()).pending and saved.draft_for(second) == "",
            pilot,
            description="removed submitted Session draft",
        )

    resumed = OuroTuiApp(
        client=await window_client(tmp_path),
        resume_session_id=first,
    )
    async with run_ready_app(resumed, size=(100, 32)) as pilot:
        await _wait_for_active_session(resumed, pilot, first)
        assert resumed.query_one(Composer).text == ""
        await resumed.workspace.sessions.new_session()
        await pilot.pause()
        assert resumed.query_one(Composer).text == "welcome edited"
        assert resumed.client.draft_configuration == configuration


@pytest.mark.asyncio
async def test_tui_close_waits_for_pending_input_draft_save(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(draft_persistence, "_INPUT_DRAFT_SAVE_DEBOUNCE_SECONDS", 0.05)
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await app.workspace.inputs.persistence.wait()
        app.workspace.inputs.remember_input_draft(None, InputContent(text="saved while closing"))

    assert TuiInputDraftStore(tmp_path).load().draft_for(None) == "saved while closing"


@pytest.mark.parametrize("close", (False, True))
@pytest.mark.parametrize("new_session", (False, True))
async def test_model_catalog_wait_keeps_composer_responsive(
    window_client, tmp_path, monkeypatch, close, new_session
):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        models = app.state.status.models

        async def slow_models():
            entered.set()
            await release.wait()
            return models

        monkeypatch.setattr(app.client.config, "models", slow_models)
        composer = app.query_one(Composer)
        popup = app.query_one(CommandPopup)
        await pilot.press("slash", *"model")
        composer.load_command("/model ", draft="")
        await asyncio.wait_for(entered.wait(), timeout=2)
        try:
            if new_session:
                await app.workspace.sessions.new_session()
                composer.load_command("/model ", draft="")
            await asyncio.wait_for(pilot.press(*"default"), timeout=2)
            assert composer.text == "/model default"
            await pilot.press("down", "enter")
            assert composer.text == "/model default"
            if close:
                await asyncio.wait_for(pilot.press("escape"), timeout=2)
                assert not popup.display
        finally:
            release.set()
        await wait_for_workers(
            app, [worker for worker in app.workers if worker.group == "model-menu"]
        )
        await pilot.pause()
        if close:
            assert not popup.display
        else:
            assert composer.text == "/model default"
            assert popup.choices.argument_command.name == "/model"
            assert popup.choices.selected_argument.value == "local/default"


async def test_closing_popup_and_clearing_multiline_draft_restore_tail(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 24)) as pilot:
        view = app.query_one(ConversationView)
        await view.load_transcript(project_transcript_entries(_scrollable_messages()))
        await wait_for_history_render(pilot)
        await pilot.pause()
        bottom = view.scroll_y
        assert bottom > 0
        composer = app.query_one(Composer)
        for key in ("slash", "@"):
            composer.load_text("")
            await pilot.press(key)
            await pilot.pause()
            assert view.scroll_y > bottom
            await pilot.press("escape")
            await pilot.pause()
            assert view.scroll_y == view.max_scroll_y == bottom
        composer.load_text("a\nb\nc")
        await pilot.pause()
        assert view.scroll_y > bottom
        composer.load_text("")
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y == bottom


@pytest.mark.parametrize("action", ["bottom", "reload", "collapse", "output"])
async def test_interaction_release_holds_rows_only_until_tail_changes(
    window_client, tmp_path, action
):
    from ouro.tui.runtime.models import PendingInteraction
    from ouro.tui.workspace.conversation.history_models import TranscriptEntry

    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 24)) as pilot:
        view = app.query_one(ConversationView)
        await view.set_reasoning_expanded(True)
        transcript = (
            *project_transcript_entries(_scrollable_messages()),
            TranscriptEntry(kind="assistant", reasoning="One\nTwo", text="answer"),
        )
        await view.load_transcript(transcript)
        await wait_for_history_render(pilot)
        await pilot.pause()
        bottom = view.scroll_y
        app.workspace.interactions.sync_interaction(
            PendingInteraction("approval", "run", "call", "Read", "session", "batch", 1)
        )
        await pilot.pause()
        held = view.scroll_y
        assert held > bottom
        app.workspace.interactions.sync_interaction(None)
        await pilot.pause()
        assert view.scroll_y == held
        if action == "reload":
            await view.load_transcript(transcript[:-1])
            await wait_for_history_render(pilot)
        elif action == "collapse":
            await view.set_reasoning_expanded(False)
        elif action == "output":
            await view.add_command_output("new")
            await pilot.pause()
            assert view.scroll_y == held
            for _ in range(10):
                await view.add_command_output("more")
        else:
            await pilot.press("alt+end")
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        if action == "bottom":
            assert view.scroll_y == bottom
        elif action == "output":
            assert view.scroll_y > held
        else:
            assert view.scroll_y < bottom

import asyncio
import threading
from pathlib import Path

import pytest
from textual import events
from textual.widgets import Input, OptionList, Static, TextArea

import ouro.tui.workspace.conversation.markdown_stream as conversation_history_markdown_stream
from ouro.bootstrap import build_configuration
from ouro.config.reasoning import openai_chat_completions_effort_reasoning
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.reasoning import ReasoningRequest
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.tools import ToolActivityRow
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.view import ConversationView
from tests.app.support import ModelStub
from tests.app.test_engine import call
from tests.tui.helpers import (
    current_menu,
    release_on_exit,
    resize_terminal,
    run_ready_app,
    visible_label,
    wait_for_plugin_command,
    wait_for_workers,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
async def test_long_live_markdown_closes_without_blocking_the_ui_event_loop(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 24)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.append_assistant("```python\n")
        await conversation.append_assistant("x" * 4_096)
        entered = threading.Event()
        release = threading.Event()
        parser_threads: list[int] = []
        block_starts = conversation_history_markdown_stream._block_starts

        def blocking_block_starts(source: str) -> list[int]:
            assert threading.get_ident() != event_loop_thread
            parser_threads.append(threading.get_ident())
            entered.set()
            release.wait()
            return block_starts(source)

        monkeypatch.setattr(
            conversation_history_markdown_stream, "_block_starts", blocking_block_starts
        )
        event_loop_thread = threading.get_ident()
        finishing = asyncio.create_task(conversation.finish_assistant())

        try:
            parser_entered = await asyncio.to_thread(entered.wait, 30)
            event_loop_remained_responsive = not finishing.done()
        finally:
            release.set()
            await asyncio.gather(finishing, return_exceptions=True)
        await finishing

        assert parser_entered is True
        assert event_loop_remained_responsive is True
        assert parser_threads != [event_loop_thread]
        assert not conversation.query_one(AssistantTurn).display


@pytest.mark.asyncio
async def test_tool_batch_mounts_once_after_the_complete_streamed_text(window_client, tmp_path):
    release = asyncio.Event()
    from ouro.config.runtime import RuntimeSettingsResolver

    RuntimeSettingsResolver(tmp_path).update_permissions(
        tool_policy=("ouro.host/tools/Read", "ask")
    )
    RuntimeSettingsResolver(tmp_path).update_tool_execution(mode="parallel", max_concurrency=4)
    prefix = "".join(f"[{i}]" for i in range(129))

    class BatchProvider(ModelStub):
        async def stream(self, request):
            await release.wait()
            for i in range(129):
                yield ProviderStreamEvent("text_delta", text=f"[{i}]")
            for i in range(4):
                yield call("Read", {"path": str(tmp_path / str(i))}, i)
            yield ProviderStreamEvent("done")

    client = await window_client(tmp_path, BatchProvider(), configured=True)
    observer = await window_client(tmp_path)
    sid = (await observer.request("POST", "/v1/sessions", approval_mode="ask"))["meta"][
        "session_id"
    ]
    app = OuroTuiApp(home=tmp_path, client=client, resume_session_id=sid)
    async with run_ready_app(app, size=(100, 32)) as pilot, release_on_exit(release):
        await observer.request("POST", f"/v1/sessions/{sid}/inputs", payload={"text": "Inspect."})
        release.set()
        await _wait_until(
            lambda: len(app.query(ToolActivityRow)) == 4, pilot, description="complete tool batch"
        )
        history = app.query_one(ConversationHistory)
        await history.wait_until_rendered()
        assert sum(entry.text.count(prefix) for entry in history.entries) == 1
        assert [row.tool_call_id for row in app.query(ToolActivityRow)] == [
            f"call-{i}" for i in range(4)
        ]
        result = (await observer.request("GET", f"/v1/sessions/{sid}"))["state"]["active_run_id"]
        await observer.request("POST", f"/v1/sessions/{sid}/runs/{result}/abort")


@pytest.mark.asyncio
async def test_enabled_without_effort_shows_the_resolved_default_level(
    window_client, tmp_path: Path
) -> None:
    reasoning = openai_chat_completions_effort_reasoning(
        activation="toggle",
        supported_efforts=("low", "high"),
        default=ReasoningRequest(mode="enabled", effort="low"),
    )
    app = OuroTuiApp(
        home=tmp_path, client=await window_client(tmp_path, configured=True, reasoning=reasoning)
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        indicator = app.query_one(ActivityIndicator)
        assert "low" in visible_label(indicator)

        await pilot.press("slash", *"thinking", "enter", *"enabled", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert "low" in visible_label(indicator)


@pytest.mark.asyncio
async def test_action_menu_remains_usable_in_a_short_terminal(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 60)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")

        choices = app.screen.query_one("#choice-list", OptionList)
        hint = app.screen.query_one("#choice-hint", Static)
        await resize_terminal(pilot, 48, 12)
        assert choices.region.height > 0 and choices.region in app.screen.region
        assert hint.region in app.screen.region
        app.screen.query_one("#choice-filter", Input).value = "Keyboard help"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="KEYBOARD HELP")


@pytest.mark.asyncio
async def test_unselected_real_model_keeps_draft_instead_of_running_faux(
    window_client, tmp_path: Path
) -> None:
    build_configuration(tmp_path).models.add_provider(
        display_name="Primary", provider_type="openai"
    )
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        composer.load_text("Choose a real model first")
        await pilot.press("enter")
        await _wait_for_worker_group(app, pilot, group="run")

        assert app.client.selection.session_id is None
        assert composer.text == "Choose a real model first"
        assert "faux" not in visible_label(app.query_one(ActivityIndicator)).casefold()


@pytest.mark.asyncio
async def test_alt_navigation_shortcuts_preempt_all_focused_text_inputs(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        composer = app.query_one("#composer", TextArea)
        composer.text = "draft"
        composer.focus()
        app.post_message(events.Key("alt+x", "x"))
        await pilot.pause()
        assert composer.text == "draft"

        app.post_message(events.Key("alt+p", "p"))
        await _wait_for_screen(app, ChoiceScreen, title="PLUGINS")

        plugin_options = app.screen.query_one("#choice-list", OptionList)
        assert plugin_options.get_option("agent_context") is not None
        assert plugin_options.get_option("plan") is not None
        assert composer.text == "draft"

        plugin_screen = app.screen
        plugin_filter = plugin_screen.query_one("#choice-filter", Input)
        plugin_filter.value = "tool"
        plugin_filter.focus()
        app.post_message(events.Key("alt+x", "x"))
        await pilot.pause()
        assert app.screen is plugin_screen
        assert plugin_filter.value == "tool"

        app.post_message(events.Key("alt+p", "p"))
        await pilot.pause()

        assert app.screen is plugin_screen
        assert plugin_filter.value == "tool"


@pytest.mark.asyncio
async def test_alt_menu_shortcuts_are_idempotent_and_do_not_stack_screens(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("alt+p")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGINS")
        for _ in range(3):
            await pilot.press("alt+p")
            await _wait_for_screen(app, ChoiceScreen, title="PLUGINS")

        await pilot.press("escape")
        assert not isinstance(app.screen, ChoiceScreen)


@pytest.mark.asyncio
async def test_navigation_menu_routes_ctrl_c_to_abort_without_closing(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    aborted = False

    async def abort() -> None:
        nonlocal aborted
        aborted = True

    monkeypatch.setattr(app.window, "has_active_run", lambda: True)
    monkeypatch.setattr(app.workspace.commands, "abort_run", abort)

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)

        copied: list[str] = []
        monkeypatch.setattr(app.screen_stack[0], "_clipboard_writer", copied.append)
        filter_input = menu.query_one(Input)
        filter_input.value = "Theme"
        await pilot.press("ctrl+a", "ctrl+c")
        assert copied == ["Theme"]
        assert app.clipboard == "Theme"
        assert aborted is False
        await pilot.press("end")

        await pilot.press("ctrl+c")
        await pilot.pause()

        assert aborted is True
        assert app.screen is menu


@pytest.mark.parametrize("submit", (False, True))
async def test_model_selection_wait_does_not_block_new_input(
    window_client, tmp_path, monkeypatch, submit
):
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path, two_routes=True))
    entered, release = asyncio.Event(), asyncio.Event()
    submitted = asyncio.Event()
    async with run_ready_app(app) as pilot:
        select_model = app.client.select_model
        submit_prompt = app.client.submit

        async def record_submit(*args, **kwargs):
            submitted.set()
            return await submit_prompt(*args, **kwargs)

        async def slow_select(value):
            entered.set()
            await release.wait()
            return await select_model(value)

        monkeypatch.setattr(app.client, "select_model", slow_select)
        monkeypatch.setattr(app.client, "submit", record_submit)
        await pilot.press("slash", *"model", "enter")
        pending = asyncio.create_task(pilot.press("enter"))
        await asyncio.wait_for(entered.wait(), timeout=2)
        try:
            await asyncio.wait_for(pending, timeout=2)
            await pilot.press(*"Next prompt")
            assert app.query_one(Composer).text == "Next prompt"
            assert "Working" in visible_label(app.query_one(ActivityIndicator))
            if submit:
                await asyncio.wait_for(pilot.press("enter", *"Follow-up"), timeout=2)
                assert not submitted.is_set()
                assert app.query_one(Composer).text == "Follow-up"
        finally:
            release.set()
        await wait_for_workers(
            app,
            [worker for worker in app.workers if worker.group == "composer-command"],
        )
        if submit:
            await asyncio.wait_for(submitted.wait(), timeout=2)
        await pilot.pause()
        assert app.query_one(Composer).text == ("Follow-up" if submit else "Next prompt")
        assert "Working" not in visible_label(app.query_one(ActivityIndicator))


@pytest.mark.asyncio
async def test_plan_status_keeps_its_conversation_notice(window_client, tmp_path: Path) -> None:
    client = await window_client(tmp_path, configured=True)
    await client.request("PATCH", "/v1/plugins/plan", enabled=True)
    app = OuroTuiApp(home=tmp_path, client=client)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("slash", *"plan status", "enter")
        await wait_for_plugin_command(pilot)
        await app.query_one(ConversationHistory).wait_until_rendered()

        notices = tuple(
            entry.text
            for entry in app.query_one(ConversationHistory).entries
            if entry.kind == "notice"
        )
        assert notices == ("Plan mode phase: inactive.",)
        assert "Plan mode phase: inactive." in "\n".join(
            line.text for line in app.query_one(ConversationHistory).buffer.lines
        )
        assert app.query_one(ConversationView).showing_welcome is False


@pytest.mark.asyncio
async def test_noop_abort_does_not_notify_when_ready_status_is_visible(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+c")
        await pilot.pause()

        assert "Ready" in visible_label(app.query_one(ActivityIndicator))
        assert not list(app.screen.query_one("#textual-toastrack").query("Toast"))

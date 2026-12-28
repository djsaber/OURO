import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from rich.text import Text
from textual import events
from textual.widgets import Input, OptionList, Static

from ouro.bootstrap import build_configuration
from ouro.config.models import AvailableModel
from ouro.kernel.reasoning import ReasoningCapability, ReasoningRequest
from ouro.kernel.schedule import TaskSchedule, next_occurrence
from ouro.kernel.task import AgentTaskTarget, TaskRecord
from ouro.kernel.task import AgentTaskTarget as ScheduledTarget
from ouro.providers.engine import EngineProvider
from ouro.serialization.provider import ModelMetadata, ProviderStreamEvent, RuntimeAdapter
from ouro.server.discovery import Endpoint, publish
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TaskConfiguration, TaskCounts, TuiSystemStatus
from ouro.tui.terminal.theme import theme_for
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.tasks import TaskConfigurationScreen
from ouro.tui.workspace.composer.catalog import resolve_command
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.view import ConversationView
from tests.server.test_engine_server import windows
from tests.tui.helpers import (
    choose_menu,
    release_on_exit,
    run_ready_app,
    wait_for_events,
    wait_for_menu_action,
    wait_until,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen


async def choose(pilot, app, value, *, identity=None):
    await choose_menu(pilot, value, identity=identity)
    await pilot.pause()


@pytest.mark.parametrize(
    ("timezone", "expected"),
    [
        ("Asia/Shanghai", "2026-09-05T19:50:00+00:00"),
        ("America/New_York", "2026-09-06T07:50:00+00:00"),
    ],
)
def test_new_task_uses_system_wall_time_and_edit_preserves_explicit_zone(
    tmp_path,
    monkeypatch,
    timezone,
    expected,
):
    monkeypatch.setattr("ouro.tui.workflows.tasks.get_localzone_name", lambda: timezone)
    model = AvailableModel(
        key="test/plain",
        provider_id="test",
        endpoint_id="plain",
        model_id="plain",
    )
    screen = TaskConfigurationScreen(
        models=(model,), workspace=str(tmp_path), default_model=model.key
    )
    screen.values.update(
        {
            "description": "Run at local 03:50",
            "starts": "2026-09-06 03:44:28",
            "at": "03:50",
        }
    )
    config = screen.draft()
    assert config.schedule.timezone == timezone
    assert next_occurrence(config.schedule, config.schedule.starts_at) == datetime.fromisoformat(
        expected
    )
    explicit = replace(config, schedule=replace(config.schedule, timezone="UTC"))
    edited = TaskConfigurationScreen(models=(model,), workspace=None, configuration=explicit)
    assert edited.draft().schedule.timezone == "UTC"
    screen.values["model"] = "default"
    with pytest.raises(ValueError, match="set a default model first"):
        screen.draft()
    screen._system_default_model = model
    assert screen.draft().target.model == "default"
    with_default = TaskConfigurationScreen(
        models=(model,),
        workspace=str(tmp_path),
        default_model="default",
        system_default_model=model,
    )
    assert with_default.values["model"] == "default"


def test_task_editor_can_repair_an_old_empty_workspace(tmp_path):
    model = AvailableModel(
        key="test/plain", provider_id="test", endpoint_id="plain", model_id="plain"
    )
    task = TaskRecord(
        "Repair",
        TaskSchedule("hourly", datetime.now(UTC)),
        AgentTaskTarget("Inspect", "", model.key),
        enabled=False,
        status="paused",
    )
    editor = TaskConfigurationScreen(models=(model,), workspace=".", configuration=task)
    assert editor.values["workspace"] == ""
    with pytest.raises(ValueError, match="workspace"):
        editor.draft()
    editor.values["workspace"] = str(tmp_path)
    assert editor.draft().target.workspace == str(tmp_path)


async def test_new_task_preselects_configured_system_default_model(
    window_client, tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    build_configuration(tmp_path).models.add_provider(
        display_name="Primary", provider_type="openai", make_default=True
    )
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose(pilot, app, "+ task")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        assert app.screen.values["model"] == "default"


async def test_task_menu_saves_multiline_instructions_and_pauses_schedule(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = app.screen
        await choose(pilot, app, "+ task")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        form = app.screen
        assert next(row for row in form._choices if row.value == "title").label == "Title"
        save = next(row for row in form._choices if row.value == "save")
        assert (save.label, save.group) == ("Save", "ACTIONS")
        await choose(pilot, app, "Instructions")
        assert app.screen is form
        options = form.query_one(OptionList)
        prompt = options.get_option("description").prompt
        assert isinstance(prompt, Text) and len(prompt.plain.split("\n")) == 3
        description = "Summarize the repository.\nInclude tests and open questions."
        form.post_message(events.Paste("Summarize the repository."))
        await pilot.pause()
        await pilot.press("ctrl+enter")
        form.post_message(events.Paste("Include tests and open questions."))
        await pilot.pause()
        assert form.editor.text == description
        await pilot.press("enter")
        assert form._editing_value is None
        assert form.values["description"] == description
        row = next(row for row in form._choices if row.value == "description")
        assert row.trailing == "Summarize the repository."
        assert len(app.console.render_lines(options.get_option("description").prompt)) == 1
        await choose(pilot, app, "Instructions")
        await pilot.press("ctrl+u")
        form.post_message(events.Paste("Cancelled\r\npaste\nthird\nfourth"))
        await pilot.pause()
        assert form.editor.text == "Cancelled\npaste\nthird\nfourth"
        prompt = options.get_option("description").prompt
        assert isinstance(prompt, Text) and len(prompt.plain.split("\n")) == 3
        await pilot.press("up", "home", "X", "escape")
        assert form.values["description"] == description
        initial_timezone = form.values["timezone"]
        await choose(pilot, app, "Time zone")
        await _wait_for_screen(app, ChoiceScreen, title="TASK TIME ZONE")
        options = app.screen.query_one(OptionList)
        assert options.get_option_at_index(options.highlighted).id == initial_timezone
        assert [choice.value for choice in app.screen._choices if choice.marker] == [
            initial_timezone
        ]
        await pilot.press("escape")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        assert form.values["timezone"] == initial_timezone
        await choose(pilot, app, "Time zone")
        await _wait_for_screen(app, ChoiceScreen, title="TASK TIME ZONE")
        await choose(pilot, app, "Shanghai")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        await choose(pilot, app, "Save", identity="save")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await wait_for_menu_action(pilot, menu)
        tasks = await app.client.sessions.tasks()
        assert len(tasks) == 1
        task = tasks[0]
        assert task.target.prompt == description
        assert task.target.approval_mode == "review"
        assert task.target.unattended is True
        assert task.target.session_mode == "new"
        assert task.schedule.timezone == "Asia/Shanghai"
        await choose(pilot, app, "Manage tasks")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        assert [row.value for row in app.screen._choices] == [task.task_id]
        await choose(pilot, app, "Summarize")
        await _wait_for_screen(app, ChoiceScreen, title=f"TASK • {task.title}")
        await choose(pilot, app, "Pause")
        await wait_for_menu_action(pilot, app.screen)
        assert not (await app.client.sessions.task(task.task_id)).enabled
        assert app.state.status.system.task_counts.paused == 1
        await pilot.press("escape", "escape", "escape")
        rendered = str(app.query_one("#welcome-task-counts", Static).content)
        assert rendered == "0/0 completed"


async def test_task_delete_and_status_actions_stay_on_shared_menu(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        model = (await app.client.config.models())[0]
        task = await app.client.sessions.save_task(
            TaskConfiguration(
                schedule=TaskSchedule(
                    frequency="daily", starts_at=datetime.now(UTC) + timedelta(days=1)
                ),
                target=AgentTaskTarget(
                    prompt="Delete this scheduled task", workspace=str(tmp_path), model=model.key
                ),
            )
        )
        await pilot.pause()
        assert app.state.status.system.task_counts.waiting == 0
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose(pilot, app, "Refresh tasks")
        await wait_until(
            lambda: app.state.status.system.task_counts.waiting == 1,
            pilot,
            description="task status refreshed",
        )
        assert app.state.status.system.task_counts.waiting == 1
        await choose(pilot, app, "Manage tasks")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        await choose(pilot, app, "Delete this scheduled task")
        await _wait_for_screen(app, ChoiceScreen, title="TASK • Delete this scheduled task")
        menu = app.screen
        rows = menu._choices
        assert [(row.label, row.group) for row in rows] == [
            ("Waiting", "STATUS"),
            ("History", "STATUS"),
            ("Edit", "CONFIGURATION"),
            ("Pause", "CONFIGURATION"),
            ("Delete", "CONFIGURATION"),
            ("Stop run", "ACTIONS"),
            ("Refresh", "ACTIONS"),
        ]
        assert next(row for row in rows if row.value == "interrupt").disabled
        delete_prompt = app.screen.query_one(OptionList).get_option("delete").prompt
        assert isinstance(delete_prompt, Text)
        await choose(pilot, app, "Delete")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE TASK")
        await pilot.press("escape")
        await wait_for_menu_action(pilot, menu)
        assert await app.client.sessions.task(task.task_id)
        await choose(pilot, app, "Delete")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE TASK")
        await choose(pilot, app, "Delete")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        assert not await app.client.sessions.tasks()
        assert app.state.status.system.task_counts.waiting == 0
        assert app.screen._choices[0].label == "No tasks yet"


async def test_task_queries_refresh_on_page_entry_and_explicit_refresh(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        task = await app.client.sessions.save_task(
            TaskConfiguration(
                schedule=TaskSchedule(
                    frequency="daily", starts_at=datetime.now(UTC) + timedelta(days=1)
                ),
                target=AgentTaskTarget(
                    prompt="Review task",
                    workspace=str(tmp_path),
                    model=(await app.client.config.models())[0].key,
                ),
            )
        )
        await pilot.press("ctrl+t")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        assert app.state.status.system.task_counts.waiting == 1
        menu = app.screen
        before = menu._choices
        await app.client.sessions.set_task_enabled(task, False)
        await pilot.pause()
        assert menu._choices == before
        assert app.state.status.system.task_counts.paused == 0
        await menu.refresh_choices()
        assert app.state.status.system.task_counts.paused == 1
        assert next(row for row in menu._choices if row.value == task.task_id).trailing == "Paused"


async def test_task_list_keeps_inactive_tasks_selectable(window_client, tmp_path, monkeypatch):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        task = await app.client.sessions.save_task(
            TaskConfiguration(
                schedule=TaskSchedule(
                    frequency="daily", starts_at=datetime.now(UTC) + timedelta(days=1)
                ),
                target=AgentTaskTarget(
                    prompt="Paused task",
                    workspace=str(tmp_path),
                    model=(await app.client.config.models())[0].key,
                ),
            )
        )
        await app.client.sessions.set_task_enabled(task, False)
        paused = await app.client.sessions.task(task.task_id)
        records = [paused] + [
            replace(task, task_id=status, status=status)
            for status in ("waiting", "running", "completed", "failed", "interrupted")
        ]
        monkeypatch.setattr(app.client.sessions, "tasks", AsyncMock(return_value=records))
        await pilot.press("ctrl+t")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        assert len(app.screen._choices) == len(records)
        for row in app.screen._choices:
            assert not row.disabled
        await choose(pilot, app, "Paused task")
        await _wait_for_screen(app, ChoiceScreen, title=f"TASK • {task.title}")
        assert next(row for row in app.screen._choices if row.value == "toggle").label == "Resume"
        await choose(pilot, app, "Resume")
        await wait_for_menu_action(pilot, app.screen)
        assert (await app.client.sessions.task(task.task_id)).enabled
        await choose(pilot, app, "Refresh")
        await wait_for_menu_action(pilot, app.screen)
        assert next(row for row in app.screen._choices if row.value == "toggle").label == "Pause"


async def test_welcome_task_counts_show_only_actionable_activity(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(140, 34)) as pilot:
        welcome = app.query_one(WelcomePanel)
        counts = TaskCounts(
            waiting=2,
            running=1,
            paused=4,
            completed=5,
            failed=3,
            interrupted=2,
            awaiting_approval=1,
            completed_executions=7,
            failed_executions=3,
        )
        welcome.set_system_status(TuiSystemStatus(task_counts=counts))
        await pilot.pause()
        content = app.query_one("#welcome-task-counts", Static).content
        assert isinstance(content, Text)
        assert content.plain == "7/10 completed • 2 waiting • 1 running • 1 approval"
        welcome.set_system_status(
            TuiSystemStatus(task_counts=TaskCounts(completed_executions=8, failed_executions=3))
        )
        assert app.query_one("#welcome-task-counts", Static).content.plain == "8/11 completed"


async def test_task_status_refresh_discards_result_after_host_closes(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    refresh = None
    try:
        async with run_ready_app(app):
            previous = app.state.status.system

            async def delayed_status():
                entered.set()
                await release.wait()
                return TaskCounts(waiting=1), None

            monkeypatch.setattr(app.client.sessions, "task_status", delayed_status)
            refresh = asyncio.create_task(app.window.sync_task_status())
            await asyncio.wait_for(entered.wait(), 2)
    finally:
        release.set()
        if refresh is not None:
            await refresh
    assert app.state.status.system == previous


@pytest.mark.parametrize(
    ("field", "title", "current"),
    [
        ("Schedule", "TASK SCHEDULE", "daily"),
        ("Session", "TASK SESSION", "new"),
        ("Approval", "TOOL APPROVAL", "review"),
        ("Repeat unit", "REPEAT UNIT", "days"),
    ],
)
async def test_task_picker_marks_and_focuses_selected_option(
    window_client, tmp_path, field, title, current
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose(pilot, app, "+ task")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        if field == "Repeat unit":
            await choose(pilot, app, "Schedule")
            await _wait_for_screen(app, ChoiceScreen, title="TASK SCHEDULE")
            await choose(pilot, app, "Custom")
            await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        await choose(pilot, app, field)
        await _wait_for_screen(app, ChoiceScreen, title=title)
        screen = app.screen
        selected = [choice for choice in screen._choices if choice.marker]
        assert len(selected) == 1
        assert selected[0].value == current
        assert selected[0].marker == theme_for(screen).selected_choice_marker
        options = screen.query_one(OptionList)
        assert options.get_option_at_index(options.highlighted).id == current
        if field == "Approval":
            command, _ = resolve_command("/approval")
            assert [(choice.label, choice.trailing) for choice in screen._choices] == [
                (argument.display_label, argument.description)
                for argument in command.argument_options
            ]


async def test_new_task_uses_symbolic_default_independently_of_session_model(
    window_client, tmp_path
):
    configuration = build_configuration(tmp_path)
    routes = {}
    for provider_name in ("alpha", "zeta"):
        created = configuration.models.add_provider(
            display_name=provider_name.title(),
            provider_type="custom",
            protocol="openai-chat-completions",
            base_url=f"https://{provider_name}.example.invalid/v1",
            api_key="test-key",
        )
        provider_id = created.changed_provider_id
        assert provider_id is not None
        endpoints = configuration.models.add_endpoint(
            provider_id, display_name="Chat", model=f"{provider_name}-model"
        )
        endpoint_id = endpoints.changed_endpoint_id
        assert endpoint_id is not None
        routes[provider_name] = f"{provider_id}/{endpoint_id}"
    zeta_provider, zeta_endpoint = routes["zeta"].split("/", 1)
    configuration.models.use_endpoint(zeta_provider, zeta_endpoint)
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        assert {model.key for model in await app.client.config.models()} == set(routes.values())
        await app.client.select_model(routes["alpha"])
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose(pilot, app, "+ task")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        assert app.screen.values["model"] == "default"
        assert app.screen._system_default_model.key == routes["zeta"]
        model_row = next(choice for choice in app.screen._choices if choice.value == "model")
        assert model_row.trailing == "Default model"
        await pilot.press("escape")
        alpha_provider, alpha_endpoint = routes["alpha"].split("/", 1)
        configuration.models.use_endpoint(alpha_provider, alpha_endpoint)
        await choose(pilot, app, "+ task")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        assert app.screen.values["model"] == "default"
        assert app.screen._system_default_model.key == routes["alpha"]
        model_row = next(choice for choice in app.screen._choices if choice.value == "model")
        assert model_row.trailing == "Default model"
        await pilot.press("escape")


async def test_ctrl_t_uses_shared_task_navigation_without_stacking_or_replacing_editor(
    window_client, tmp_path
):
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+t")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        menu = app.screen
        assert menu.navigation_id == "tasks"
        await pilot.press("ctrl+t", "ctrl+t")
        assert app.screen is menu and len(app.screen_stack) == 2
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is menu
        await pilot.press("ctrl+t")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        assert app.screen is menu
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose(pilot, app, "+ task")
        await _wait_for_screen(app, TaskConfigurationScreen, title="CREATE TASK")
        form = app.screen
        await choose(pilot, app, "Instructions")
        await pilot.press("a", "ctrl+t")
        assert app.screen is form and form.editor.text == "a"
        await pilot.press("escape", "escape")


async def test_task_menu_opens_on_an_empty_home(tmp_path):
    app = OuroTuiApp(home=tmp_path)
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+t")
        await _wait_for_screen(app, ChoiceScreen, title="TASKS")
        assert app.screen._choices[0].label == "No tasks yet"


async def test_tab_cycles_session_domains_even_when_some_are_empty(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        client = app.client.sessions.engine
        task_session = await client.request(
            "POST", "/v1/sessions", title="Background", namespace="task"
        )
        await pilot.pause()
        await pilot.press("ctrl+o")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
        menu = app.screen
        assert not app.screen._choices
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • TASK")
        assert [choice.value for choice in app.screen._choices] == [
            task_session["meta"]["session_id"]
        ]
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • SUBAGENT")
        assert not app.screen._choices
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • ARCHIVED")
        assert not app.screen._choices
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
        assert not app.screen._choices
        focused = app.focused
        await pilot.press("shift+tab")
        await pilot.pause()
        assert menu.query_one("#choice-title", Static).render().plain == "SESSION • USER"
        assert app.focused is focused
        assert app.screen is menu


class StreamingTaskProvider:
    provider_id = "faux"

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.prompts: list[str] = []

    async def stream(self, *, model, messages, system_prompt="", tools=None, request_context=None):
        self.prompts.append(
            next(
                m.text_content
                for m in reversed(messages)
                if m.role == "user" and not m.text_content.startswith("<unattended-mode-reminder>")
            )
        )
        yield ProviderStreamEvent(type="text_delta", text="Before attachment. ")
        self.started.set()
        await self.release.wait()
        yield ProviderStreamEvent(type="text_delta", text="After attachment.")
        yield ProviderStreamEvent(type="done")


@asynccontextmanager
async def task_windows(tmp_path, provider):
    wire = EngineProvider(
        RuntimeAdapter(provider, ModelMetadata(model_id="faux", provider_id="faux"))
    )
    async with windows(tmp_path, wire) as (engine, server, client, _):
        publish(
            tmp_path / "engine.json",
            Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""),
        )
        yield engine, client


def schedule_now(engine, tmp_path, prompt, *, title=None):
    instant = datetime.now(UTC)
    task = engine.tasks.create(
        title or prompt,
        TaskSchedule("custom", instant, unit="minutes"),
        ScheduledTarget(prompt, str(tmp_path), "default"),
        at=instant,
    )
    assert engine.tasks.dispatch_due(instant) == 1
    return engine.tasks.store.get_task(task.task_id)


async def test_edit_scheduled_prompt_only_rewrites_the_open_session(tmp_path):
    provider = StreamingTaskProvider()
    provider.release.set()
    build_configuration(tmp_path).models.add_provider(
        display_name="Primary", provider_type="openai", make_default=True
    )
    app = OuroTuiApp(home=tmp_path)
    async with (
        task_windows(tmp_path, provider) as (engine, _),
        run_ready_app(app) as pilot,
    ):
        task = schedule_now(engine, tmp_path, "News summary")
        store = engine.tasks.store
        await wait_until(
            lambda: store.get_task(task.task_id).active_execution_id is None,
            pilot,
            description="scheduled run settled",
        )
        original = store.get_task(task.task_id)
        executions = store.list_executions(task.task_id)
        await app.workspace.sessions.open_session(task.session_id)
        await pilot.press("slash", *"edit", "enter")
        popup = app.query_one(CommandPopup)
        await wait_until(
            lambda: popup.argument_command is not None, pilot, description="edit message menu"
        )
        option = popup.selected_argument
        assert option is not None and (option.value, option.description) == ("#1", "News summary")

        await pilot.press("enter")
        composer = app.query_one(Composer)
        await wait_until(
            lambda: composer.context_element is not None and not composer.disabled,
            pilot,
            description="scheduled prompt ready to edit",
        )
        assert composer.input_text == "News summary"
        await pilot.press("end", "space", *"today", "enter")
        await wait_until(
            lambda: (
                len(provider.prompts) == 2
                and app.query_one(ConversationView).user_turn_summaries() == ("News summary today",)
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="edited task session completed",
        )
        assert app.client.selection.session_id == task.session_id
        assert provider.prompts == ["News summary", "News summary today"]
        messages = engine.sessions.query.list_messages(task.session_id).messages
        [prompt] = [m for m in messages if m.role == "user"]
        assert prompt.text == "News summary today"
        assert prompt.meta["session_input_source"] == "user"
        assert store.get_task(task.task_id) == original
        assert store.list_executions(task.task_id) == executions


@pytest.mark.parametrize("entry", ["sessions", "history"])
async def test_background_run_stays_silent_and_attaching_restores_live_stream(tmp_path, entry):
    provider = StreamingTaskProvider()
    build_configuration(tmp_path).models.add_provider(
        display_name="Primary", provider_type="openai", make_default=True
    )
    app = OuroTuiApp(home=tmp_path)
    async with (
        task_windows(tmp_path, provider) as (engine, _),
        run_ready_app(app, size=(120, 40)) as pilot,
        release_on_exit(provider.release),
    ):
        task = schedule_now(engine, tmp_path, "Describe the workspace", title="Background stream")
        await wait_for_events(provider.started, pilot=pilot, description="background model stream")
        await pilot.pause()
        assert app.client.selection.session_id is None
        assert app.query_one(ConversationView).showing_welcome
        current = engine.tasks.store.get_task(task.task_id)
        if entry == "sessions":
            await pilot.press("ctrl+o")
            await _wait_for_screen(app, ChoiceScreen, title="SESSION • USER")
            await pilot.press("tab")
            await _wait_for_screen(app, ChoiceScreen, title="SESSION • TASK")
            await pilot.press("enter")
        else:
            await pilot.press("ctrl+t")
            await _wait_for_screen(app, ChoiceScreen, title="TASKS")
            await choose(pilot, app, "Background stream")
            await _wait_for_screen(
                app,
                ChoiceScreen,
                title=theme_for(app).section_separator.join(("TASK", "Background stream")),
            )
            await choose(pilot, app, "History")
            await _wait_for_screen(
                app,
                ChoiceScreen,
                title=theme_for(app).section_separator.join(("TASK HISTORY", "LATEST 50")),
            )
            await pilot.press("enter")
        await wait_until(
            lambda: (
                app.state.session.projection is not None
                and app.state.session.projection.session_id == current.session_id
            ),
            pilot,
            description="attached task Session",
        )
        assert not app.state.session.read_only

        def transcript():
            return (
                app.query_one(ConversationHistory).rendered_text
                + app.query_one(AssistantTurn).source
            )

        await wait_until(
            lambda: "Before attachment." in transcript(), pilot, description="live task text"
        )
        app.query_one(Composer).load_text("Follow up from the task session")
        await pilot.press("enter")
        await wait_until(
            lambda: app.query_one(QueuedInputPanel).display,
            pilot,
            description="queued task follow-up",
        )
        provider.release.set()
        await wait_until(
            lambda: (
                app.state.session.projection.activity.status == "completed"
                and "Follow up from the task session" in provider.prompts
                and all(
                    text in transcript() for text in ("Before attachment.", "After attachment.")
                )
                and not app.query_one(QueuedInputPanel).display
            ),
            pilot,
            description="completed task follow-up and transcript",
        )
        assert app.client.selection.session_id == current.session_id
        messages = engine.sessions.query.list_messages(current.session_id).messages
        assert any(message.text == "Follow up from the task session" for message in messages)
        assert len(engine.tasks.store.list_executions(task.task_id)) == 1


@pytest.mark.parametrize("entry", ["session", "menu"])
async def test_tui_cancels_a_queued_task_before_it_can_start(tmp_path, entry):
    provider = StreamingTaskProvider()
    app = OuroTuiApp(home=tmp_path)
    async with (
        task_windows(tmp_path, provider) as (engine, client),
        run_ready_app(app, size=(100, 34)) as pilot,
        release_on_exit(provider.release),
    ):
        async with asyncio.timeout(30):
            occupying = await client.request(
                "POST", "/v1/sessions", input={"text": "Occupy the worker"}, input_id="first"
            )
            await provider.started.wait()
            task = schedule_now(engine, tmp_path, "Task must never reach the model")
            assert task.active_execution_id is not None
            run = engine.sessions.query.get_run(
                task.session_id, engine.tasks.store.list_executions(task.task_id)[0].run_id
            )
            assert run.status == "queued"
            if entry == "session":
                await app.workspace.sessions.open_session(task.session_id)
                assert app.state.session.projection.activity.status == "queued", (
                    app.state.session.projection
                )
                app.workspace.commands.action_abort()
            else:
                await pilot.press("ctrl+t")
                await _wait_for_screen(app, ChoiceScreen, title="TASKS")
                await choose(pilot, app, "Task must never reach the model")
                await _wait_for_screen(
                    app,
                    ChoiceScreen,
                    title=theme_for(app).section_separator.join(
                        ("TASK", "Task must never reach the model")
                    ),
                )
                rows = {row.value: row for row in app.screen._choices}
                assert rows["delete"].disabled
                assert not rows["interrupt"].disabled
                await choose(pilot, app, "Stop run")
            await wait_until(
                lambda: engine.tasks.store.get_task(task.task_id).active_execution_id is None,
                pilot,
                description="cancelled task execution",
            )
            task = engine.tasks.store.get_task(task.task_id)
            assert task.active_execution_id is None
            assert task.status == "waiting"
            assert engine.tasks.store.list_executions(task.task_id)[0].status == "interrupted"
            provider.release.set()
            await client.follow_input(occupying["meta"]["session_id"], "first")
            assert provider.prompts == ["Occupy the worker"]


async def test_task_model_change_resets_and_validates_thinking(window_client, tmp_path):
    plain = AvailableModel(
        key="test/plain",
        provider_id="test",
        endpoint_id="plain",
        model_id="plain",
    )
    thinking = plain.model_copy(
        update={
            "key": "test/thinking",
            "endpoint_id": "thinking",
            "model_id": "thinking",
            "reasoning": ReasoningCapability(
                activation="always_on",
                supported_efforts=("low", "high"),
                default=ReasoningRequest(mode="enabled", effort="low"),
            ),
        }
    )
    start = datetime(2026, 9, 7, 9, 12, 34, 123456, tzinfo=UTC)
    config = TaskConfiguration(
        schedule=TaskSchedule(frequency="daily", starts_at=start),
        target=AgentTaskTarget(
            prompt="Do the scheduled work",
            workspace=str(tmp_path),
            model=thinking.key,
            reasoning=asdict(ReasoningRequest(mode="enabled", effort="high")),
        ),
    )
    screen = TaskConfigurationScreen(models=(thinking, plain), workspace=None, configuration=config)
    assert screen.draft() == config
    assert "high" in {row.value for row in screen.reasoning_options()}
    assert "disabled" not in {row.value for row in screen.reasoning_options()}
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        app.push_screen(screen)
        await pilot.pause()
        await choose(pilot, app, "Model thinking")
        await _wait_for_screen(app, ChoiceScreen, title="MODEL THINKING")
        assert [choice.value for choice in app.screen._choices] == ["low", "high"]
        assert [choice.value for choice in app.screen._choices if choice.marker] == ["high"]
        await choose(pilot, app, "Low")
        await _wait_for_screen(app, TaskConfigurationScreen, title="EDIT TASK")
        assert screen.draft().target.reasoning["effort"] == "low"
        screen.query_one("#choice-filter", Input).value = ""
        await pilot.pause()
        options = screen.query_one(OptionList)
        options.highlighted = options.get_option_index("model")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TASK MODEL")
        assert [choice.value for choice in app.screen._choices if choice.marker] == [thinking.key]
        await choose(pilot, app, "plain")
        await _wait_for_screen(app, TaskConfigurationScreen, title="EDIT TASK")
        assert screen.draft().target.reasoning == asdict(ReasoningRequest())
        assert "high" not in {row.value for row in screen.reasoning_options()}
        assert next(row for row in screen._choices if row.value == "reasoning").disabled
        screen._reasoning = ReasoningRequest(mode="enabled", effort="high")
        with pytest.raises(ValueError, match="does not support reasoning controls"):
            screen.draft()
        assert next(row for row in screen.rows() if row.value == "save").disabled

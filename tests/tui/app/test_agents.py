from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import Input, OptionList

from ouro.config.agent_profiles import AgentToolOptionView
from ouro.config.views import AgentRuntimeConfigView
from ouro.kernel.delegation import SpawnPolicy
from ouro.kernel.message import MessageRecord
from ouro.kernel.values import now
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TuiAgentRuntimeConfiguration
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.agent_forms import (
    AgentDefinitionConfigurationScreen,
    AgentDispatchPolicyScreen,
)
from ouro.tui.workflows.settings_forms import CompactionConfigurationScreen
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import current_menu, run_ready_app, screen_text, wait_for_menu_action
from tests.tui.helpers import wait_for_screen as _wait_for_screen


async def test_permission_change_preserves_policy_when_no_models_are_available():
    config = AgentRuntimeConfigView(
        config_path="agents.json", spawn_policy=SpawnPolicy(allowed_model_patterns=("team/*",))
    )
    updates = []

    async def update(change):
        updates.append(change)

    screen = AgentDispatchPolicyScreen(config, models=(), on_update=update)
    app = App()
    async with app.run_test() as pilot:
        await app.push_screen(screen)
        screen.refresh_fields("agent-policy-mcp")
        await pilot.press("enter")
        await wait_for_menu_action(pilot, screen)
        assert updates == [TuiAgentRuntimeConfiguration(allow_mcp=False)]
        assert screen.draft() == TuiAgentRuntimeConfiguration()


async def test_agent_switches_update_running_engine_without_committing_models(
    window_client, tmp_path
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, notifications=True) as pilot:
        config = app.client.config
        models = await config.models()
        screen = AgentDispatchPolicyScreen(
            await config.agent_runtime_configuration(),
            models=models,
            on_update=config.update_agent_runtime,
        )
        await app.push_screen(screen)
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="ALLOWED SUBAGENT MODELS")
        await pilot.press("enter", "escape")
        await _wait_for_screen(app, AgentDispatchPolicyScreen, title="SUBAGENT PERMISSIONS")
        assert "Unsaved" in screen_text(app)
        for key in ("async", "sync", "mcp", "write"):
            screen.refresh_fields(f"agent-policy-{key}")
            await pilot.press("enter")
        # Disabling the last execution mode must leave it enabled.
        assert screen.toggles["agent-policy-sync"]
        assert not screen.toggles["agent-policy-async"]
        assert "Unsaved" in screen_text(app)
        await pilot.press("escape")
        capabilities = await app.client.sessions.capabilities()
        policy = capabilities["spawn_policy"]
        assert policy["allowed_execution_modes"] == ["sync"]
        assert policy["allow_mcp"] is False and policy["allow_write"] is False
        assert policy["allowed_model_patterns"] == ["*"]
        spawn = next(tool for tool in capabilities["tools"] if tool["name"] == "SpawnAgent")
        mode = spawn["parameters_schema"]["properties"]["execution_mode"]
        assert mode["enum"] == ["sync"] and mode["default"] == "sync"


@pytest.mark.asyncio
async def test_choice_page_refreshes_in_place_after_a_child_operation() -> None:
    app: App[None] = App()
    label = "Before"

    async def refresh_choices() -> tuple[Choice, ...]:
        return (Choice("item", label),)

    async def update_item(_selected: str) -> tuple[Choice, ...] | None:
        nonlocal label
        label = "After"
        return None

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(
            ChoiceScreen(
                title="ITEMS",
                placeholder="Filter items…",
                choices=(Choice("item", label),),
                on_select=update_item,
                on_refresh=refresh_choices,
            )
        )
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert current_menu(app)._choices == (Choice("item", "After"),)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_child_communication_uses_shared_harness_visibility(
    window_client, tmp_path: Path, enabled: bool
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    delegated = MessageRecord(
        message_id="task",
        created_at=now(),
        role="harness",
        content="Inspect the delegated target",
        seq=1,
        meta={
            "session_input_source": "delegation",
            "delegation_id": "dlg_child",
            "semantic_tag": "subagent-task",
        },
    )
    follow_up = MessageRecord(
        message_id="follow",
        created_at=now(),
        role="harness",
        content="Check one more file",
        seq=2,
        meta={
            "session_input_source": "host",
            "host_source_id": "ouro.subagents/dlg_child/messages/request_follow_up",
            "semantic_tag": "subagent-message",
        },
    )

    async with run_ready_app(app):
        await app.workspace.sessions.set_harness_messages(enabled)
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(
            project_transcript_entries(
                (delegated,), show_harness_messages=conversation.show_harness_messages
            )
        )
        await conversation.add_input_message(follow_up)
        history = conversation.query_one(ConversationHistory)
        expected = [("harness", delegated.text), ("harness", follow_up.text)] if enabled else []
        assert [(entry.kind, entry.text) for entry in history.entries] == expected
        await conversation.load_transcript(
            project_transcript_entries(
                (delegated, follow_up), show_harness_messages=conversation.show_harness_messages
            )
        )
        assert [(entry.kind, entry.text) for entry in history.entries] == expected


@pytest.mark.asyncio
async def test_actions_opens_subagent_dispatch_policy(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)

        app.screen.query_one("#choice-filter", Input).value = "Subagent permissions"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(
            app,
            AgentDispatchPolicyScreen,
            title="SUBAGENT PERMISSIONS",
        )
        screen = app.screen
        assert isinstance(screen, AgentDispatchPolicyScreen)
        await screen._select_choice("agent-policy-save")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await wait_for_menu_action(pilot, menu)
        assert not list(app.query("Toast"))
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_alt_menu_shortcuts_do_not_replace_transient_choice_children(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path, configured=True))

    async with run_ready_app(app, size=(100, 42)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        actions = app.screen
        actions.query_one("#choice-filter", Input).value = "Context compaction"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, CompactionConfigurationScreen, title="CONTEXT COMPACTION")
        editor = app.screen
        options = editor.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("compaction-model")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="COMPACTION MODEL")
        transient = current_menu(app)

        for key in ("alt+p", "f1", "ctrl+p", "ctrl+o", "ctrl+s", "ctrl+t"):
            await pilot.press(key)
            await pilot.pause()
            assert app.screen is transient
        await pilot.press("escape")
        await _wait_for_screen(app, CompactionConfigurationScreen, title="CONTEXT COMPACTION")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_subagent_policy_uses_shared_grouped_inline_menu(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    results: list[object] = []

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        current = await app.client.config.agent_runtime_configuration()
        models = await app.client.config.models()
        screen = AgentDispatchPolicyScreen(
            current,
            models=models,
            on_update=app.client.config.update_agent_runtime,
        )
        app.push_screen(screen, callback=results.append)
        await pilot.pause()

        assert isinstance(screen, EditableChoiceScreen)
        assert {choice.group for choice in screen._choices} == {
            "MODELS",
            "EXECUTION",
            "CAPABILITIES",
            "ACTIONS",
        }
        options = screen.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("agent-policy-models")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="ALLOWED SUBAGENT MODELS")
        assert (
            next(
                choice for choice in current_menu(app)._choices if choice.value == models[0].key
            ).marker
            == DEFAULT_TUI_THEME.selected_choice_marker
        )
        await pilot.press("escape")
        await _wait_for_screen(
            app,
            AgentDispatchPolicyScreen,
            title="SUBAGENT PERMISSIONS",
        )

        await screen._select_choice("agent-policy-write")
        screen.update_choices(
            screen.rows(),
            preferred_value="agent-policy-save",
        )
        await pilot.press("enter")
        await pilot.pause()

        assert len(results) == 1
        assert isinstance(results[0], TuiAgentRuntimeConfiguration)
        assert results[0].allowed_model_patterns is None
        assert results[0].allowed_execution_modes is None
        assert results[0].allow_write is None
        assert not (await app.client.config.agent_runtime_configuration()).spawn_policy.allow_write
        assert results[0].allow_mcp is None


@pytest.mark.asyncio
async def test_subagent_definition_editor_does_not_limit_selected_tool_count(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    tools = tuple(
        AgentToolOptionView(
            name=f"tool_{index}",
            description=f"Tool {index}",
            effect="read_only",
            owner_id="ouro.host",
        )
        for index in range(40)
    )

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        models = await app.client.config.models()
        screen = AgentDefinitionConfigurationScreen(tools, models)
        app.push_screen(screen)
        await pilot.pause()

        assert isinstance(screen, EditableChoiceScreen)
        save = next(choice for choice in screen._choices if choice.value == "agent-definition-save")
        assert save.trailing == "Name is required"
        model_choice = next(
            choice for choice in screen._choices if choice.value == "agent-definition-model"
        )
        assert model_choice.trailing == "Conversation model"

        options = screen.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("agent-definition-model")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SUBAGENT MODEL")
        assert (
            next(
                choice
                for choice in current_menu(app)._choices
                if choice.value == "__ouro_runtime_model__"
            ).marker
            == DEFAULT_TUI_THEME.selected_choice_marker
        )
        assert (
            next(
                choice for choice in current_menu(app)._choices if choice.value == "default"
            ).disabled
            is True
        )
        screen._system_default_model = models[0]
        assert (
            next(choice for choice in screen._model_choices() if choice.value == "default").disabled
            is False
        )
        model_options = app.screen.query_one("#choice-list", OptionList)
        model_options.highlighted = model_options.get_option_index(models[0].key)
        model_options.focus()
        await pilot.press("enter")
        await _wait_for_screen(
            app,
            AgentDefinitionConfigurationScreen,
            title="CREATE SUBAGENT",
        )
        screen.values.update(
            {
                "agent-definition-name": "Tool reviewer",
                "agent-definition-description": "Review tool contracts.",
                "agent-definition-prompt": "Review every selected tool contract.",
            }
        )
        screen.values["agent-definition-tool-mode"] = "selected"
        screen._selected_tools = set(screen._tools)

        draft = screen.draft()
        tool_choices = tuple(
            choice for choice in screen.rows() if choice.value.startswith("agent-definition-tool:")
        )

        assert draft.model == models[0].key
        assert draft.tool_selection.mode == "selected"
        assert len(draft.tool_selection.names) == 40
        assert draft.approval_mode is None
        assert draft.unattended is None
        assert all(choice.trailing == "read only" for choice in tool_choices)
        assert all("selected" not in choice.trailing for choice in tool_choices)
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_subagent_definition_editor_configures_inherit_and_fixed_approval_policy(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    tools = (
        AgentToolOptionView(
            name="Read",
            description="Read files.",
            effect="read_only",
            owner_id="ouro.host",
        ),
    )

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        models = await app.client.config.models()
        screen = AgentDefinitionConfigurationScreen(tools, models)
        app.push_screen(screen)
        await pilot.pause()

        approval_choice = next(
            choice for choice in screen._choices if choice.value == "agent-definition-approval"
        )
        unattended_choice = next(
            choice for choice in screen._choices if choice.value == "agent-definition-unattended"
        )
        assert approval_choice.trailing == "Inherit parent"
        assert "creating new subagent sessions" in approval_choice.group_trailing
        assert unattended_choice.trailing == "Inherit parent"
        assert "creating new subagent sessions" in unattended_choice.group_trailing

        options = screen.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("agent-definition-approval")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SUBAGENT APPROVAL")
        picker_options = app.screen.query_one("#choice-list", OptionList)
        picker_options.highlighted = picker_options.get_option_index("full_auto")
        picker_options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, AgentDefinitionConfigurationScreen, title="CREATE SUBAGENT")

        screen.values.update(
            {
                "agent-definition-name": "Auto Worker",
                "agent-definition-description": "Runs automatically.",
                "agent-definition-prompt": "Execute bounded tasks.",
                "agent-definition-unattended": "off",
            }
        )
        draft = screen.draft()
        assert draft.approval_mode == "full_auto"
        assert draft.unattended is False

        saved = await app.client.config.save_agent_definition(None, draft)
        created = next(item for item in saved.definitions if item.name == "Auto Worker")
        assert created.approval_mode == "full_auto"
        assert created.unattended is False
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_tui_status_line_shows_read_only_subagent_approval_and_unattended_across_navigation(
    tmp_path: Path,
) -> None:
    from contextlib import closing

    from ouro.bootstrap import build_configuration
    from ouro.config.agents import AgentDefinitionsConfigManager
    from ouro.kernel.delegation import AgentProfile
    from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
    from ouro.providers import FauxProvider
    from ouro.tui.terminal.presentation import approval_status_label
    from ouro.tui.ui.widgets import ActivityIndicator
    from tests.tui.helpers import visible_label, wait_until
    from tests.tui.test_tasks import task_windows

    build_configuration(tmp_path).models.add_provider(
        display_name="Primary", provider_type="openai", make_default=True
    )
    profiles = AgentDefinitionsConfigManager(tmp_path)
    for mode in ("review", "ask"):
        profiles.create(
            AgentProfile(
                agent_id=f"pinned_{mode}",
                name=f"Pinned {mode}",
                description="Fixed interactive child.",
                system_prompt="Check.",
                approval_mode=mode,
                unattended=False,
            )
        )

    app = OuroTuiApp(home=tmp_path)
    async with (
        task_windows(tmp_path, FauxProvider()) as (engine, _),
        run_ready_app(app) as pilot,
    ):

        async def parent():
            await engine.sessions.create_with_input(
                SessionMeta(approval_mode="full_auto", unattended=True),
                SessionUiMeta("Parent"),
                QueuedInput({"text": "Start."}),
            )
            run = await engine.serve_one()
            assert run.status == "completed"
            return run

        async def child(owner, profile):
            with closing(engine.plugins.host.snapshot()) as catalog:
                link = engine.agents.spawn_host(
                    owner.session_id,
                    owner.run_id,
                    f"tui-{profile}",
                    {"agent_id": profile, "task": "Check.", "execution_mode": "async"},
                    catalog.tools,
                )
            assert (await engine.serve_one()).status == "completed"
            assert (await engine.serve_one()).status == "completed"
            assert link.child_session_id is not None
            return link.child_session_id

        first = await parent()
        inherited = await child(first, "general")
        engine.sessions.update_meta(first.session_id, {"approval_mode": "ask", "unattended": False})
        review = await child(first, "pinned_review")
        second = await parent()
        ask = await child(second, "pinned_ask")
        expected = {
            first.session_id: ("ask", False, False),
            inherited: ("full_auto", True, True),
            review: ("review", False, True),
            second.session_id: ("full_auto", True, False),
            ask: ("ask", False, True),
        }
        indicator = app.query_one(ActivityIndicator)

        async def visit(sid):
            mode, unattended, read_only = expected[sid]
            label = approval_status_label(mode, unattended=unattended)
            await app.workspace.sessions.open_session(sid)
            await wait_until(
                lambda: label in visible_label(indicator),
                pilot,
                description=f"show {label}",
            )
            assert app.state.session.read_only is read_only

        # Direct, parent-child, sibling, and reverse-mode navigation.
        for sid in (
            inherited,
            first.session_id,
            inherited,
            review,
            first.session_id,
            second.session_id,
            ask,
            second.session_id,
        ):
            await visit(sid)
        for sid, (mode, unattended, _) in expected.items():
            meta = engine.sessions.get(sid).meta
            assert (meta.approval_mode, meta.unattended) == (mode, unattended)

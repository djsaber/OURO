import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Static

from ouro.kernel.errors import PersistenceError
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import SessionCatalogEntry
from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.ui.editors import EditableChoiceScreen, MultiChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.sessions import _session_choices
from tests.tui.helpers import choose_menu, current_menu, run_ready_app, seed_child, visible_label
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


def test_workspace_groups_preserve_catalog_order_and_distinguish_full_paths(tmp_path: Path) -> None:
    template = SessionCatalogEntry(session_id="template", title="Template", catalog_status="idle")
    workspaces = ("/a/project", "/b/project", "/a/project", None, "/b/project")
    sessions = tuple(
        replace(
            template,
            session_id=f"ses_{index}",
            workspace=workspace,
            last_activity_at=datetime(2026, 10, 9, tzinfo=UTC) - timedelta(days=index),
            archived=index % 2 == 0,
        )
        for index, workspace in enumerate(workspaces)
    )
    choices = _session_choices(sessions, grouping="workspace", selected_session_id="ses_2")
    assert [(choice.value, choice.group) for choice in choices] == [
        ("ses_0", "/a/project"),
        ("ses_2", "/a/project"),
        ("ses_1", "/b/project"),
        ("ses_4", "/b/project"),
        ("ses_3", "No workspace"),
    ]
    assert [choice.value for choice in choices if choice.marker] == ["ses_2"]


@pytest.mark.parametrize("action", ["Open session", "Rename session", "Archive session"])
async def test_session_menus_share_domains_grouping_filter_and_navigation(
    window_client, tmp_path: Path, action: str
) -> None:
    workspace = str(tmp_path / "project")
    user, child = seed_child(tmp_path, workspace=workspace, namespace="task")
    client = await window_client(tmp_path)
    task = (await client.request("POST", "/v1/sessions", title="Task", namespace="task"))["meta"][
        "session_id"
    ]
    archived = (
        await client.request("POST", "/v1/sessions", title="Archived", workspace=workspace)
    )["meta"]["session_id"]
    archived_task = (
        await client.request("POST", "/v1/sessions", title="Archived task", namespace="task")
    )["meta"]["session_id"]
    for sid in (archived, archived_task):
        await client.request("PATCH", f"/v1/sessions/{sid}/ui", archived=True)
    TuiPreferencesStore(tmp_path, themes=TUI_THEMES).save(
        TuiPreferences(session_grouping="workspace")
    )
    app = OuroTuiApp(home=tmp_path, client=client)
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        parent = current_menu(app)
        title = {
            "Open session": "SESSION",
            "Rename session": "RENAME SESSION",
            "Archive session": "ARCHIVE SESSIONS",
        }[action]
        await choose_menu(pilot, action, title=f"{title} • USER")
        screen = current_menu(app)
        assert isinstance(screen, ChoiceScreen)
        for domain, expected in (
            ("USER", {user: workspace}),
            ("TASK", {task: "No workspace"}),
            ("SUBAGENT", {child: workspace}),
            (
                "ARCHIVED",
                {archived: workspace, archived_task: "No workspace"},
            ),
            ("USER", {user: workspace}),
        ):
            page_title = (
                "UNARCHIVE SESSIONS"
                if action == "Archive session" and domain == "ARCHIVED"
                else title
            )
            await _wait_for_screen(app, ChoiceScreen, title=f"{page_title} • {domain}")
            assert app.screen is screen
            assert screen.page_title.endswith(f" • {domain}")
            assert {choice.value: choice.group for choice in screen._choices} == expected
            assert "Tab switch sessions" in visible_label(screen.query_one("#choice-hint", Static))
            if domain == "ARCHIVED":
                screen.query_one(Input).value = "Archived task"
                await pilot.pause()
                options = screen.query_one(OptionList)
                assert options.highlighted is not None
                assert options.get_option_at_index(options.highlighted).id == archived_task
            await pilot.press("tab")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is parent
        assert parent.query_one(Input).value == action
        await pilot.press("tab")
        assert parent.page_title == "ACTIONS"


async def test_rename_archived_and_subagent_sessions_preserves_editor_context(
    window_client,
    tmp_path: Path,
) -> None:
    root, child = seed_child(tmp_path)
    client = await window_client(tmp_path)
    await client.request("PATCH", f"/v1/sessions/{root}/ui", archived=True)
    app = OuroTuiApp(home=tmp_path, client=client)
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Rename session", title="RENAME SESSION • USER")
        await _wait_for_screen(app, EditableChoiceScreen, title="RENAME SESSION • USER")
        screen = current_menu(app)
        assert isinstance(screen, EditableChoiceScreen)
        assert not screen._choices
        await pilot.press("tab")
        await _wait_for_screen(app, EditableChoiceScreen, title="RENAME SESSION • TASK")
        await pilot.press("tab")
        for session_id, domain in ((child, "SUBAGENT"), (root, "ARCHIVED")):
            await _wait_for_screen(app, EditableChoiceScreen, title=f"RENAME SESSION • {domain}")
            await pilot.press("enter", "ctrl+u", "n", "e", "w", "tab")
            assert screen.page_title == f"RENAME SESSION • {domain}"
            assert screen._editing_value == session_id
            await pilot.press("enter")
            await _wait_until(
                lambda: screen._editing_value is None, pilot, description="saved session title"
            )
            assert (await client.request("GET", f"/v1/sessions/{session_id}"))["ui"][
                "title"
            ] == "new"
            await pilot.press("tab")
        assert (await client.request("GET", f"/v1/sessions/{root}"))["ui"]["archived"]


@pytest.mark.parametrize("fail_save", [False, True])
async def test_session_grouping_setting_persists_only_after_success(
    window_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_save: bool
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Session grouping", title="SESSION GROUPING")
        screen = current_menu(app)
        assert [choice.value for choice in screen._choices if choice.marker] == ["date"]
        if fail_save:

            def failed_save(_preferences: TuiPreferences) -> None:
                raise PersistenceError("Preference write failed")

            monkeypatch.setattr(app.state.display.store, "save", failed_save)
        await pilot.press("down", "enter")
        await _wait_for_worker_group(app, pilot, group=f"choice-selection-{id(screen)}")
        expected = "date" if fail_save else "workspace"
        assert app.state.display.preferences.session_grouping == expected
        assert TuiPreferencesStore(tmp_path, themes=TUI_THEMES).load().session_grouping == expected
        if not fail_save:
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
            await choose_menu(pilot, "Session grouping", title="SESSION GROUPING")
        assert screen.page_title == "SESSION GROUPING"
        assert [choice.value for choice in screen._choices if choice.marker] == [expected]
        await pilot.press("escape", "escape")
    restarted = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    assert restarted.state.display.preferences.session_grouping == expected


@pytest.mark.parametrize("empty", [False, True])
async def test_delete_menu_is_archived_only_and_rechecks_before_confirmation(
    window_client, tmp_path: Path, empty: bool
) -> None:
    client = await window_client(tmp_path)
    active = (await client.request("POST", "/v1/sessions", title="Active"))["meta"]["session_id"]
    archived = (await client.request("POST", "/v1/sessions", title="Archived", namespace="task"))[
        "meta"
    ]["session_id"]
    if not empty:
        await client.request("PATCH", f"/v1/sessions/{archived}/ui", archived=True)
    with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
        db.execute("UPDATE sessions SET tags_json='{' WHERE session_id=?", (active,))
    TuiPreferencesStore(tmp_path, themes=TUI_THEMES).save(
        TuiPreferences(session_grouping="workspace")
    )
    app = OuroTuiApp(home=tmp_path, client=client)
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Delete session", title="DELETE SESSIONS • ARCHIVED")
        await _wait_for_screen(app, MultiChoiceScreen, title="DELETE SESSIONS • ARCHIVED")
        screen = current_menu(app)
        assert [choice.value for choice in screen._choices] == ([] if empty else [archived])
        assert {choice.group for choice in screen._choices} == (
            set() if empty else {"No workspace"}
        )
        assert "Tab" not in visible_label(screen.query_one("#choice-hint", Static))
        assert "Esc back" in visible_label(screen.query_one("#choice-hint", Static))
        await pilot.press("tab")
        assert screen.page_title == "DELETE SESSIONS • ARCHIVED"
        if not empty:
            await pilot.press("enter")
            await client.request("PATCH", f"/v1/sessions/{archived}/ui", archived=False)
            await pilot.press("down", "enter")
            await _wait_until(
                lambda: not screen._choices, pilot, description="refreshed archived sessions"
            )
            assert (await client.request("GET", f"/v1/sessions/{archived}"))["ui"][
                "archived"
            ] is False
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")


async def test_archive_open_and_delete_subagent_uses_existing_navigation(
    window_client, tmp_path: Path
) -> None:
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Archive session", title="ARCHIVE SESSIONS • USER")
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="ARCHIVE SESSIONS • TASK")
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="ARCHIVE SESSIONS • SUBAGENT")
        await pilot.press("enter", "down", "enter")
        await _wait_until(
            lambda: not current_menu(app)._choices, pilot, description="archived subagent"
        )
        await pilot.press("tab")
        await _wait_for_screen(app, ChoiceScreen, title="UNARCHIVE SESSIONS • ARCHIVED")
        assert [choice.value for choice in current_menu(app)._choices] == [child_id]
        await pilot.press("escape", "ctrl+o")
        await _wait_for_screen(app, ChoiceScreen, title="SESSION • ARCHIVED")
        await pilot.press("enter")
        await _wait_until(
            lambda: app.state.session.visible_id == child_id,
            pilot,
            description="opened archived subagent",
        )
        assert app.state.session.read_only
        assert app.client.selection.session_id == root_id
        await pilot.press("ctrl+n")
        await _wait_until(
            lambda: app.state.session.visible_id is None,
            pilot,
            description="returned from read-only subagent to welcome",
        )
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        app.screen.query_one(Input).value = "Delete session"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, MultiChoiceScreen, title="DELETE SESSIONS • ARCHIVED")
        await pilot.press("enter", "down", "enter")
        await _wait_until(
            lambda: app.state.session.visible_id is None and not current_menu(app)._choices,
            pilot,
            description="deleted archived subagent",
        )
        assert not app.state.session.read_only
        assert {
            entry["session_id"]
            for entry in await client.request("GET", "/v1/sessions?archived=all")
        } == {root_id}

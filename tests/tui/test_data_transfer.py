import asyncio

import pytest
from textual.widgets import Input, OptionList

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.main import main
from ouro.config.prompts import PromptConfigManager, PromptDraft
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import ActiveMode, ModeMutation, SessionMeta, SessionUiMeta
from ouro.transfer.archive import DataTransferError, read_archive
from ouro.transfer.service import DataTransferRequest, DataTransferService
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.editors import MultiChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.transfer import ArchivePathScreen, DataTransferScreen
from ouro.tui.workspace.composer.catalog import resolve_command
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from tests.transfer.transfer_data import create_session, session_titles
from tests.tui.helpers import (
    run_ready_app,
    wait_for_menu_action,
    wait_for_screen,
    wait_for_worker_group,
    wait_until,
)


def test_transfer_command_only_exports_current_session_without_arguments():
    command, argument = resolve_command("/export")
    assert command is not None and command.name == "/export"
    assert not argument
    assert not command.takes_arguments
    assert not command.input_hint
    assert resolve_command("/import")[0] is None
    assert resolve_command("/data")[0] is None


@pytest.mark.asyncio
async def test_tui_data_form_and_command_use_application_service(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = OuroTuiApp(home=tmp_path / "home")
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "export", "providers")
        async with asyncio.timeout(5):
            while not isinstance(app.screen, DataTransferScreen):
                await pilot.pause()
        screen = app.screen
        assert {choice.value for choice in screen._choices} == {
            "kind",
            "path",
            "replace",
            "submit",
        }
        archive = screen._path
        assert archive is not None and archive.parent == tmp_path
        await screen._select_choice("submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert read_archive(archive, "providers").manifest.kind == "providers"
        assert (
            main(
                [
                    "data",
                    "import",
                    "--kind",
                    "providers",
                    "--path",
                    str(archive),
                    "--home",
                    str(tmp_path / "other"),
                    "--json",
                ]
            )
            == 0
        )
        capsys.readouterr()
        result = await app.client.config.transfer_data(
            DataTransferRequest(
                action="import",
                kind="providers",
                path=archive,
                replace=True,
            )
        )
        assert result.kind == "providers"
        assert result.restart_required
        assert "__ouro_system_setting__:data.transfer" in {
            choice.value for choice in app.workspace.actions.action_choices()
        }
        assert not {"/import", "/export"}.intersection(
            choice.value for choice in app.workspace.actions.action_choices()
        )


@pytest.mark.asyncio
async def test_imported_history_opens_with_missing_dependencies_in_live_sqlite_host(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    session = SessionMeta(model_route="missing-provider/missing-model")
    sid = session.session_id
    mode = ActiveMode("review", "dev.missing", "a")
    message = MessageRecord(
        "assistant",
        [
            {
                "type": "tool_call",
                "tool_call_id": "call",
                "name": "missing_tool",
                "arguments": {},
            }
        ],
    )
    with SQLiteStore(source) as store:
        store.ledger.create_session(session, SessionUiMeta())
        run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        store.ledger.commit_turn_step(
            sid, run, messages=(message,), mode_updates=(ModeMutation("review", None, mode),)
        )
        store.ledger.finish_run(sid, run.transition("terminated", termination_reason="paused"))
        before = store.query.get_session(sid)
    archive = tmp_path / "sessions.zip"
    DataTransferService(source).transfer(
        DataTransferRequest(action="export", kind="sessions", path=archive)
    )
    app = OuroTuiApp(home=target)
    async with run_ready_app(app, size=(100, 35)):
        result = await app.client.config.transfer_data(
            DataTransferRequest(action="import", kind="sessions", path=archive)
        )
        assert result.count == 1
        loaded = await app.client.load_session(session.session_id)
        [restored_message] = loaded.snapshot.messages
        assert restored_message.message_id == message.message_id
        assert restored_message.content[0]["name"] == "missing_tool"
        assert loaded.session_controls[0].mode_id == mode.mode_id
        async with asyncio.timeout(10):
            await app.workspace.sessions.open_session(session.session_id)
        assert app.state.session.visible_id == session.session_id
        assert app.state.status.model == "Unavailable model"
        with SQLiteStore(target) as store:
            assert store.query.get_session(sid) == before
        assert not (target / "sessions" / session.session_id).exists()


async def _choose_menu_row(app, pilot, identity):
    async with asyncio.timeout(10):
        while True:
            menu = app.screen
            if (
                not isinstance(menu, ChoiceScreen)
                or not menu.is_mounted
                or not menu.query("#choice-filter")
                or not menu.query("#choice-list")
            ):
                await pilot.pause()
                continue
            menu.query_one("#choice-filter", Input).value = ""
            await pilot.pause()
            if app.screen is not menu:
                continue
            options = menu.query_one("#choice-list", OptionList)
            if any(
                options.get_option_at_index(index).id == identity
                for index in range(options.option_count)
            ):
                break
    options.highlighted = options.get_option_index(identity)
    await pilot.press("enter")
    await pilot.pause()


async def _open_data_menu(app, pilot, action, kind=None):
    await app.workspace.actions.choose_action()
    await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
    menu = app.screen
    await _choose_menu_row(app, pilot, "__ouro_system_setting__:data.transfer")
    await wait_for_screen(app, ChoiceScreen, title="DATA TRANSFER")
    assert app.screen is menu and menu._title == "DATA TRANSFER"
    await _choose_menu_row(app, pilot, action)
    if action == "import":
        await wait_for_screen(app, DataTransferScreen, title="IMPORT DATA")
        assert isinstance(app.screen, DataTransferScreen)
        assert app.screen._kind is None
        assert "kind" not in {row.value for row in app.screen._choices}
        return
    await wait_for_screen(app, ChoiceScreen, title="EXPORT DATA")
    assert app.screen is menu
    assert {row.value for row in menu._choices} == {
        "providers",
        "provider-templates",
        "mcp",
        "agents",
        "prompts",
        "sessions",
        "skills",
    }
    assert next(row for row in menu._choices if row.value == "prompts").label == (
        "Personal prompt configuration"
    )
    await _choose_menu_row(app, pilot, kind)
    await wait_for_screen(app, DataTransferScreen, title="EXPORT DATA")
    assert isinstance(app.screen, DataTransferScreen)


@pytest.mark.asyncio
async def test_tui_exports_personal_prompt_configuration(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    PromptConfigManager(home).save_entry(
        "addition",
        PromptDraft(description="Portable", text="Keep answers concise", enabled=True),
    )
    app = OuroTuiApp(home=home)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "export", "prompts")
        form = app.screen
        assert isinstance(form, DataTransferScreen)
        assert next(row for row in form._choices if row.value == "kind").trailing == (
            "Personal prompt configuration"
        )
        await _choose_menu_row(app, pilot, "submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert form._path is not None
        payload = read_archive(form._path, "prompts").manifest.data
        assert payload["prompts"]["additions"][0]["text"] == "Keep answers concise"
        assert not app.workspace.actions.data_transfer.progress.result.restart_required


@pytest.mark.asyncio
@pytest.mark.parametrize("select_all", [False, True])
async def test_session_import_selection_uses_archive_titles_and_file_browser(
    tmp_path, monkeypatch, select_all
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    create_session(source, session_id="ses_alpha", title="Alpha conversation")
    create_session(source, session_id="ses_beta", title="Beta conversation")
    create_session(source, session_id="ses_gamma", title="Gamma conversation")
    archive = tmp_path / "all sessions.zip"
    DataTransferService(tmp_path / "source").transfer(
        DataTransferRequest(action="export", kind="sessions", path=archive)
    )
    target = tmp_path / "target"
    app = OuroTuiApp(home=target)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "import")
        await pilot.pause()
        form = app.screen
        assert isinstance(form, DataTransferScreen)
        assert form._kind is None
        assert "selection" not in {row.value for row in form._choices}
        assert next(row for row in form._choices if row.value == "submit").disabled
        await _choose_menu_row(app, pilot, "path")
        await wait_for_screen(app, ArchivePathScreen, title="OPEN ARCHIVE")
        assert isinstance(app.screen, ArchivePathScreen)
        await _choose_menu_row(app, pilot, "file:all sessions.zip")
        await wait_for_menu_action(pilot, form)
        assert app.screen is form
        assert form._path == archive
        await wait_for_worker_group(app, pilot, group="archive-inspection")
        assert form._kind == "sessions"
        await _choose_menu_row(app, pilot, "selection")
        await wait_for_screen(app, ChoiceScreen, title="TRANSFER SCOPE")
        assert isinstance(app.screen, ChoiceScreen)
        if select_all:
            await _choose_menu_row(app, pilot, "all")
            await wait_for_menu_action(pilot, form)
            assert form._identities == ()
        else:
            await _choose_menu_row(app, pilot, "selected")
            await wait_for_screen(app, MultiChoiceScreen, title="SELECT SESSIONS")
            assert isinstance(app.screen, MultiChoiceScreen)
            assert {row.label for row in app.screen._choices} == {
                "Beta conversation",
                "Alpha conversation",
                "Gamma conversation",
            }
            options = app.screen.query_one("#choice-list", OptionList)
            for identity in ("ses_alpha", "ses_beta"):
                options.highlighted = options.get_option_index(identity)
                await pilot.press("space")
            await pilot.press("enter")
            await _choose_menu_row(app, pilot, "__multi_confirm__")
            await wait_for_worker_group(app, pilot, group="transfer-selection")
            assert set(form._identities) == {"ses_alpha", "ses_beta"}
            await _choose_menu_row(app, pilot, "selection")
            await _choose_menu_row(app, pilot, "selected")
            await wait_for_screen(app, MultiChoiceScreen, title="SELECT SESSIONS")
            assert app.screen._selected == {"ses_alpha", "ses_beta"}
            await pilot.press("escape")
            await wait_for_worker_group(app, pilot, group="transfer-selection")
        assert app.screen is form
        assert next(row for row in form._choices if row.value == "replace").trailing_badge == "Skip"
        await _choose_menu_row(app, pilot, "submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert set(session_titles(target)) == (
            {"ses_alpha", "ses_beta", "ses_gamma"} if select_all else {"ses_alpha", "ses_beta"}
        )


@pytest.mark.asyncio
async def test_export_picker_uses_default_filename_and_cancel_keeps_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "backups").mkdir()
    app = OuroTuiApp(home=tmp_path / "home")
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "export", "providers")
        await pilot.pause()
        form = app.screen
        assert isinstance(form, DataTransferScreen)
        original = form._path
        await _choose_menu_row(app, pilot, "path")
        await _choose_menu_row(app, pilot, "directory:backups")
        await wait_for_menu_action(pilot, app.screen)
        await pilot.press("escape")
        await wait_for_menu_action(pilot, form)
        assert app.screen is form
        assert form._path == original
        await _choose_menu_row(app, pilot, "path")
        await _choose_menu_row(app, pilot, "directory:backups")
        await wait_for_menu_action(pilot, app.screen)
        await _choose_menu_row(app, pilot, "save")
        await wait_for_menu_action(pilot, form)
        assert app.screen is form
        assert form._path == tmp_path / "backups" / original.name
        await _choose_menu_row(app, pilot, "submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert read_archive(form._path, "providers").manifest.kind == "providers"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_first", [False, True])
async def test_transfer_progress_stays_in_menu_and_outlives_picker(
    tmp_path, monkeypatch, fail_first
):
    monkeypatch.chdir(tmp_path)
    app = OuroTuiApp(home=tmp_path / "home")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    notices = []
    original = app.client.config.transfer_data

    async def delayed(request):
        calls.append(request)
        entered.set()
        await release.wait()
        if fail_first and len(calls) == 1:
            raise DataTransferError("Archive cannot be written")
        return await original(request)

    monkeypatch.setattr(app.client.config, "transfer_data", delayed)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        monkeypatch.setattr(
            app.workspace.actions.data_transfer,
            "_notify",
            lambda message, **kwargs: notices.append((message, kwargs)),
        )
        history = app.query_one(ConversationHistory)
        before = [(entry.kind, entry.text) for entry in history.entries]
        await _open_data_menu(app, pilot, "export", "providers")
        await pilot.pause()
        form = app.screen
        assert isinstance(form, DataTransferScreen)
        try:
            await _choose_menu_row(app, pilot, "submit")
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert app.screen is form
            assert any(row.loading for row in form._choices)
            assert next(row for row in form._choices if row.value == "submit").disabled
            app.workspace.actions.data_transfer.submit(form._request())
            assert len(calls) == 1
            await _choose_menu_row(app, pilot, "replace")
            assert form.toggles["replace"]
            assert not calls[0].replace
            await pilot.press("escape", "escape", "escape", "escape")
            await pilot.pause()
            await pilot.press(*"draft")
            assert app.query_one(Composer).text == "draft"
            await _open_data_menu(app, pilot, "export", "providers")
            await pilot.pause()
            reopened = app.screen
            assert isinstance(reopened, DataTransferScreen) and reopened is not form
            assert any(row.loading for row in reopened._choices)
        finally:
            release.set()
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert app.screen is reopened
        assert not any(row.loading for row in reopened._choices)
        if fail_first:
            assert any(row.label == "Export failed" for row in reopened._choices)
            assert notices[-1][1]["title"] == "Export failed"
            assert notices[-1][1]["severity"] == "error"
            await _choose_menu_row(app, pilot, "submit")
            await wait_for_worker_group(app, pilot, group="data-transfer-operation")
            assert len(calls) == 2
        assert any(row.value == "result:0" for row in reopened._choices)
        assert len(notices) == (2 if fail_first else 1)
        assert notices[-1][1]["title"] == "Export completed"
        assert notices[-1][1]["markup"] is False
        assert "Provider configuration exported to" in notices[-1][0]
        assert [(entry.kind, entry.text) for entry in history.entries] == before


@pytest.mark.asyncio
async def test_export_command_pins_current_session_and_rejects_empty_or_arguments(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    create_session(home, session_id="ses_current", title="Current")
    create_session(home, session_id="ses_other", title="Other")
    app = OuroTuiApp(home=home)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        welcome = app.screen
        await app.workspace.commands.dispatch_command("/export")
        await pilot.pause()
        assert app.screen is welcome
        assert app.workspace.actions.data_transfer.progress is None
        await app.workspace.sessions.open_session("ses_current")
        await app.workspace.commands.dispatch_command("/export sessions")
        assert app.screen is welcome
        await pilot.press("slash", *"export", "enter")
        await wait_for_screen(app, DataTransferScreen, title="EXPORT CURRENT SESSION")
        form = app.screen
        assert isinstance(form, DataTransferScreen)
        assert form._request().identities == ("ses_current",)
        assert form._request().kind == "sessions"
        assert "selection" not in {row.value for row in form._choices}
        assert next(row for row in form._choices if row.value == "kind").disabled
        await _choose_menu_row(app, pilot, "submit")
        async with asyncio.timeout(10):
            while app.workspace.actions.data_transfer.progress.running:
                await pilot.pause()
        assert app.workspace.actions.data_transfer.progress.result.count == 1
        target = DataTransferService(tmp_path / "target")
        target.transfer(DataTransferRequest(action="import", kind="sessions", path=form._path))
        assert list(session_titles(tmp_path / "target")) == ["ses_current"]


@pytest.mark.asyncio
async def test_data_menu_returns_through_pages_without_changing_conversation(tmp_path):
    app = OuroTuiApp(home=tmp_path / "home")
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "export", "skills")
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="EXPORT DATA")
        menu = app.screen
        assert menu._title == "EXPORT DATA"
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="DATA TRANSFER")
        assert app.screen is menu and menu._title == "DATA TRANSFER"
        await _choose_menu_row(app, pilot, "import")
        await wait_for_screen(app, DataTransferScreen, title="IMPORT DATA")
        assert isinstance(app.screen, DataTransferScreen)
        assert app.screen._kind is None
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="DATA TRANSFER")
        await pilot.press("escape")
        await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is menu and menu._title == "ACTIONS"


@pytest.mark.asyncio
async def test_export_session_selection_displays_identity_as_trailing_label(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    create_session(home, session_id="ses_alpha", title="Conversation")
    create_session(home, session_id="ses_beta", title="Conversation")
    app = OuroTuiApp(home=home)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "export", "sessions")
        form = app.screen
        await _choose_menu_row(app, pilot, "selection")
        await _choose_menu_row(app, pilot, "selected")
        await wait_for_screen(app, MultiChoiceScreen, title="SELECT SESSIONS")
        assert isinstance(app.screen, MultiChoiceScreen)
        assert {(row.label, row.trailing, row.description) for row in app.screen._choices} == {
            ("Conversation", "ses_alpha", ""),
            ("Conversation", "ses_beta", ""),
        }
        app.screen.query_one("#choice-filter", Input).value = "ses_beta"
        await pilot.pause()
        await pilot.press("space", "enter")
        await _choose_menu_row(app, pilot, "__multi_confirm__")
        await wait_until(
            lambda: form._identities == ("ses_beta",),
            pilot,
            description="export session selection applied",
        )
        assert form._identities == ("ses_beta",)
        await _choose_menu_row(app, pilot, "submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert app.workspace.actions.data_transfer.progress.result.count == 1


@pytest.mark.asyncio
async def test_import_detects_file_type_resets_options_and_recovers_from_invalid_file(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    create_session(source, session_id="ses_source", title="Source")
    transfer = DataTransferService(source)
    config = tmp_path / "one.zip"
    sessions = tmp_path / "two.zip"
    invalid = tmp_path / "three.zip"
    transfer.transfer(DataTransferRequest(action="export", kind="providers", path=config))
    transfer.transfer(DataTransferRequest(action="export", kind="sessions", path=sessions))
    invalid.write_bytes(b"not an archive")
    app = OuroTuiApp(home=tmp_path / "target")
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "import")
        form = app.screen

        async def choose_file(path):
            await _choose_menu_row(app, pilot, "path")
            await _choose_menu_row(app, pilot, f"file:{path.name}")
            await wait_for_menu_action(pilot, form)
            await wait_for_worker_group(app, pilot, group="archive-inspection")

        await choose_file(config)
        assert form._kind == "providers"
        await _choose_menu_row(app, pilot, "replace")
        assert form.toggles["replace"]
        await choose_file(sessions)
        assert form._kind == "sessions" and not form.toggles["replace"]
        await _choose_menu_row(app, pilot, "selection")
        await _choose_menu_row(app, pilot, "selected")
        await wait_for_screen(app, MultiChoiceScreen, title="SELECT SESSIONS")
        await pilot.press("space", "enter")
        await _choose_menu_row(app, pilot, "__multi_confirm__")
        await wait_for_worker_group(app, pilot, group="transfer-selection")
        assert form._identities == ("ses_source",)
        await choose_file(invalid)
        assert form._kind is None and not form._identities
        assert any(row.value == "archive-status" and row.description for row in form._choices)
        assert next(row for row in form._choices if row.value == "submit").disabled
        assert app.workspace.actions.data_transfer.progress.request is None
        invalid.write_bytes(config.read_bytes())
        await choose_file(invalid)
        assert form._kind == "providers" and form._archive_error is None
        await _choose_menu_row(app, pilot, "submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        assert app.workspace.actions.data_transfer.progress.result.kind == "providers"
        assert (tmp_path / "target" / "config" / "providers.json").is_file()


@pytest.mark.asyncio
async def test_archive_detection_keeps_navigation_responsive_and_discards_replaced_read(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    transfer = DataTransferService(tmp_path / "source")
    first, second = tmp_path / "one.zip", tmp_path / "two.zip"
    transfer.transfer(DataTransferRequest(action="export", kind="providers", path=first))
    transfer.transfer(DataTransferRequest(action="export", kind="mcp", path=second))
    app = OuroTuiApp(home=tmp_path / "target")
    entered, release = asyncio.Event(), asyncio.Event()
    identify = app.client.config.data_archive_kind

    async def delayed(path):
        if path == first:
            entered.set()
            await release.wait()
        return await identify(path)

    monkeypatch.setattr(app.client.config, "data_archive_kind", delayed)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "import")
        form = app.screen
        try:
            await _choose_menu_row(app, pilot, "path")
            await _choose_menu_row(app, pilot, "file:one.zip")
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert any(row.loading for row in form._choices)
            assert next(row for row in form._choices if row.value == "submit").disabled
            await _choose_menu_row(app, pilot, "path")
            await _choose_menu_row(app, pilot, "file:two.zip")
            await wait_for_menu_action(pilot, form)
            await wait_for_worker_group(app, pilot, group="archive-inspection")
            assert form._kind == "mcp"
            assert form._request().path == second
            assert not any(row.loading for row in form._choices)
        finally:
            release.set()
        await pilot.pause()
        assert form._kind == "mcp"
        assert app.workspace.actions.data_transfer.progress.request is None


@pytest.mark.asyncio
@pytest.mark.parametrize("picker", ("selection", "path"))
async def test_selection_loading_can_be_cancelled_without_reopening_picker(
    tmp_path, monkeypatch, picker
):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    create_session(home, session_id="ses_one")
    app = OuroTuiApp(home=home)
    entered, release = asyncio.Event(), asyncio.Event()
    load_items = (
        app.client.config.data_transfer_items
        if picker == "selection"
        else ArchivePathScreen._path_choices
    )

    async def delayed(request):
        entered.set()
        await release.wait()
        return await load_items(request)

    if picker == "selection":
        monkeypatch.setattr(app.client.config, "data_transfer_items", delayed)
    else:
        monkeypatch.setattr(ArchivePathScreen, "_path_choices", delayed)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "export", "sessions")
        form = app.screen
        await _choose_menu_row(app, pilot, picker)
        if picker == "selection":
            await _choose_menu_row(app, pilot, "selected")
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert app.screen is form
        if picker == "selection":
            assert next(row for row in form._choices if row.value == "selection").loading
        await pilot.press("escape")
        menu = app.screen
        assert menu is not form
        release.set()
        await wait_for_menu_action(pilot, form)
        await wait_for_worker_group(app, pilot, group="transfer-selection")
        await pilot.pause()
        assert app.screen is menu


@pytest.mark.asyncio
async def test_import_form_skips_existing_sessions_while_engine_runs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, session_id="ses_one", title="Incoming")
    create_session(target, session_id="ses_one", title="Original")
    archive = tmp_path / "sessions.zip"
    DataTransferService(source).transfer(
        DataTransferRequest(action="export", kind="sessions", path=archive)
    )
    app = OuroTuiApp(home=target)
    async with run_ready_app(app, size=(100, 35)) as pilot:
        await _open_data_menu(app, pilot, "import")
        form = app.screen
        await _choose_menu_row(app, pilot, "path")
        await _choose_menu_row(app, pilot, "file:sessions.zip")
        await wait_for_menu_action(pilot, form)
        await wait_for_worker_group(app, pilot, group="archive-inspection")
        policy = next(row for row in form._choices if row.value == "replace")
        assert policy.disabled and policy.trailing_badge == "Skip"
        assert "--replace" in policy.description
        await _choose_menu_row(app, pilot, "submit")
        await wait_for_worker_group(app, pilot, group="data-transfer-operation")
        result = app.workspace.actions.data_transfer.progress.result
        assert result is not None
        assert (result.count, result.skipped, result.replaced) == (0, 1, 0)
        assert session_titles(target)["ses_one"] == "Original"

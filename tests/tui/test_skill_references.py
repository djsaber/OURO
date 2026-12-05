from __future__ import annotations

import asyncio
import threading

import pytest

from ouro.application.inputs.skills import resolve_user_activation
from ouro.core.input_content import InputContent, InputFileReference, InputSkillReference
from ouro.skills import SkillManager
from ouro.skills.context import SkillDirectory
from ouro.skills.models import skills_by_location
from ouro.tui.app import OuroTuiApp
from ouro.tui.composer.drafts import TuiInputDraftStore
from ouro.tui.composer.input import Composer
from ouro.tui.composer.popup import CommandPopup
from tests.input_facts import queued_input
from tests.tui.helpers import run_ready_app, wait_for_worker_group, wait_for_workers
from tests.tui.test_history_commands import application_at


def application_with_skills(home):
    for name in ("reviewer", "writer"):
        path = home / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use {name}.\n---\nInstructions for {name}.\n",
            encoding="utf-8",
        )
    application = application_at(home)
    application.runtime.default_workspace = str(home)
    return application


async def test_skill_multiselect_is_inline_atomic_and_preserves_the_draft(tmp_path):
    paths = [
        tmp_path / "skills" / folder / "SKILL.md" for folder in ("personal-review", "team-review")
    ]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_text(
            f"---\nname: review\ndescription: Use {path.parent.name}.\n---\n", encoding="utf-8"
        )
    app = OuroTuiApp(application=application_at(tmp_path))
    async with run_ready_app(app, size=(80, 28)) as pilot:
        composer = app.query_one(Composer)
        composer.load_text("before after")
        composer.move_cursor((0, 0))
        screen = app.screen
        await pilot.press("@")
        popup = app.query_one(CommandPopup)
        assert [item.name for item in popup._commands] == ["@file", "@skill"]
        await pilot.press(*"skill", "enter")
        await wait_for_worker_group(app, pilot, group="skill-options")
        assert app.focused is composer and app.screen is screen
        assert composer.draft_content == InputContent(text="before after")
        await pilot.press("space", "down", "space", "enter")
        content = composer.input_content
        assert content.text == "before after"
        assert [(item.name, item.location) for item in content.skills] == [
            ("review", str(path)) for path in paths
        ]
        assert [item.text_offset for item in content.skills] == [0, 0]
        assert not popup.display and app._controller.session_id is None
        composer.move_cursor(composer.document.end)
        await pilot.press("backspace")
        assert [item.location for item in composer.input_content.skills] == [str(paths[0])]
        composer.undo()
        assert composer.input_content == content
        composer.redo()
        assert len(composer.input_content.skills) == 1
        composer.undo()
        composer.move_cursor((0, 0))
        await pilot.press("@", *"skill", "enter")
        await wait_for_worker_group(app, pilot, group="skill-options")
        assert not app._skill_picker.options
        await pilot.press("escape")
        assert composer.input_content == content


async def test_skill_menu_discovers_external_install_and_filters_without_rescanning(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    application = application_at(home)
    app = OuroTuiApp(application=application)
    async with run_ready_app(app) as pilot:
        source = tmp_path / "reviewer"
        source.mkdir()
        (source / "SKILL.md").write_text(
            "---\nname: reviewer\ndescription: Review code.\n---\nOriginal instructions.\n",
            encoding="utf-8",
        )
        installed = SkillManager(home).install(str(source)).skills[0].target / "SKILL.md"
        read_directory = SkillDirectory.__call__
        reads = []

        def discover(directory, workspace):
            reads.append(True)
            return read_directory(directory, workspace)

        monkeypatch.setattr(SkillDirectory, "__call__", discover)
        composer = app.query_one(Composer)
        await pilot.press("@", *"skill", "enter")
        workers = [worker for worker in app.workers if worker.group == "skill-options"]
        await wait_for_workers(app, workers)
        await pilot.pause()
        assert [item.value for item in app._skill_picker.options] == [str(installed)]
        assert len(reads) == 1
        await pilot.press(*"rev", "backspace", "space")
        assert len(reads) == 1
        await pilot.press("enter")
        assert [item.name for item in composer.input_content.skills] == ["reviewer"]
        installed.write_text(
            "---\nname: reviewer\ndescription: Updated review.\n---\nCurrent instructions.\n",
            encoding="utf-8",
        )
        await pilot.press("enter")
        await wait_for_workers(app, [worker for worker in app.workers if worker.group == "run"])
        snapshot = application.runtime.store.load_session(app._controller.session_id)
        activation = next(item for item in snapshot.messages if item.skill_activations)
        assert activation.skill_activations[0].instructions == installed.read_text(encoding="utf-8")


async def test_skill_menu_loading_keeps_composer_responsive_and_discards_closed_results(
    tmp_path, monkeypatch
):
    app = OuroTuiApp(application=application_with_skills(tmp_path))
    async with run_ready_app(app) as pilot:
        read_directory = SkillDirectory.__call__
        started = threading.Event()
        release = threading.Event()

        def delayed_discovery(directory, workspace):
            started.set()
            assert release.wait(timeout=10)
            return read_directory(directory, workspace)

        monkeypatch.setattr(SkillDirectory, "__call__", delayed_discovery)
        try:
            composer = app.query_one(Composer)
            composer.load_text("draft")
            composer.move_cursor((0, 0))
            await pilot.press("@", *"skill", "enter")
            assert await asyncio.to_thread(started.wait, 3)
            await pilot.press(*"rev", "enter")
            assert app._skill_picker.loading
            assert app._controller.session_id is None
            await pilot.press("escape")
            assert composer.text == "draft"
            assert not app.query_one(CommandPopup).display
        finally:
            release.set()
            workers = [worker for worker in app.workers if worker.group == "skill-options"]
            await wait_for_workers(app, workers)
        assert app._skill_picker is None
        assert composer.text == "draft"
        assert not app.query_one(CommandPopup).display


@pytest.mark.parametrize("submit_key", ("enter", "ctrl+g"))
async def test_mixed_references_survive_restart_and_form_one_complete_attachment_harness(
    tmp_path, monkeypatch, submit_key
):
    app = OuroTuiApp(application=application_with_skills(tmp_path))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.insert_skills(
            tuple(
                InputSkillReference(
                    name=name, location=str(tmp_path / "skills" / name / "SKILL.md")
                )
                for name in ("reviewer", "writer")
            )
        )
        files = []
        for directory in ("one", "two"):
            path = tmp_path / directory / "notes.txt"
            path.parent.mkdir()
            path.write_text(f"Contents from {directory}.", encoding="utf-8")
            files.append(
                InputFileReference(name=path.name, path=str(path), workspace=str(tmp_path))
            )
        composer.insert_attachments(tuple(files))
        composer.insert_plain_paste("inspect")
        original = composer.input_content
        display = composer.text
        await pilot.pause()
    assert TuiInputDraftStore(tmp_path).load().content_for(None) == original

    application = application_with_skills(tmp_path)
    restarted = OuroTuiApp(application=application)
    errors = []
    monkeypatch.setattr(restarted, "notify", lambda message, **kwargs: errors.append(message))
    async with run_ready_app(restarted) as pilot:
        composer = restarted.query_one(Composer)
        assert composer.input_content == original and composer.text == display
        await pilot.press(submit_key)
        await wait_for_workers(
            restarted, [w for w in restarted.workers if w.group == "run"], timeout=10
        )
        await pilot.pause()
        assert not errors
        snapshot = application.runtime.store.load_session(restarted._controller.session_id)
        [receipt] = [item for item in snapshot.messages if item.semantic_tag == "attachments"]
        assert receipt.role == "harness" and len(receipt.input_attachments) == 2
        for directory in ("one", "two"):
            assert f"Contents from {directory}." in receipt.text_content
        [body] = [item for item in snapshot.messages if item.role == "user"]
        assert body.text_content == "inspect"
        assert [item.name for item in body.skill_activations] == ["reviewer", "writer"]
        assert len({item.path for item in body.input_attachments}) == 2
        await restarted._edit_message("#1")
        await pilot.pause()
        assert composer.input_content == original
        assert "Edit Message" in composer.text


@pytest.mark.parametrize("key", ("escape", "ctrl+a"))
async def test_cancel_skill_menu_preserves_existing_elements(tmp_path, key):
    app = OuroTuiApp(application=application_with_skills(tmp_path))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_input(
            InputContent(text="draft", skills=(InputSkillReference(name="reviewer"),))
        )
        original = composer.input_content
        composer.move_cursor((0, 0))
        await pilot.press("@", *"skill", "enter", "space")
        if key == "escape":
            await pilot.press(key)
        else:
            composer.load_text("")
        await pilot.pause()
        assert composer.input_content == original
        assert not app.query_one(CommandPopup).display


async def test_rejected_skill_submission_restores_all_elements(tmp_path):
    app = OuroTuiApp(application=application_at(tmp_path))
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.load_input(
            InputContent(text="task", skills=(InputSkillReference(name="missing"),))
        )
        original = composer.input_content
        await pilot.press("enter")
        await wait_for_workers(app, [w for w in app.workers if w.group == "run"], timeout=10)
        await pilot.pause()
        assert composer.input_content == original
        assert app._controller.session_id is None


async def test_unqueue_restores_multiple_skills_and_files_after_an_existing_draft(tmp_path):
    application = application_with_skills(tmp_path)
    runtime = application.runtime
    session = runtime.create_session(title="queued references")
    app = OuroTuiApp(application=application, resume_session_id=session.session_id)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        composer.insert_skills(
            tuple(
                InputSkillReference(
                    name=name, location=str(tmp_path / "skills" / name / "SKILL.md")
                )
                for name in ("reviewer", "writer")
            )
        )
        composer.insert_attachments(
            (InputFileReference(name="a.txt", path=str(tmp_path / "a.txt")),)
        )
        composer.insert_plain_paste("task")
        original = composer.input_content
        entries = skills_by_location(await runtime.available_skills())
        activations = tuple(resolve_user_activation(entries, ref) for ref in original.skills)
        _, queued, _ = runtime.queued_inputs.enqueue(
            session_id=session.session_id,
            item=queued_input(
                runtime.store.load_runtime_session(session.session_id).session,
                prompt=original.text,
                skill_activations=activations,
                attachments=original.attachments,
            ),
        )
        composer.load_text("draft")
        await pilot.pause()
        await app._unqueue_message(queued.queue_id)
        assert composer.input_content == InputContent(text="draft").followed_by(original)
        assert not runtime.pending_user_inputs(session.session_id)

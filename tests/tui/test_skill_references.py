from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from ouro.application.inputs.skills import resolve_user_activation
from ouro.core.input_content import (
    InputContent,
    InputFileReference,
    InputSkillReference,
    SkillPackageId,
)
from ouro.core.prompt_policies import (
    PromptPolicyDecision,
    PromptPolicyRegistration,
    PromptPolicyRegistry,
)
from ouro.skills import SkillCatalog, SkillDirectory
from ouro.tui.app import OuroTuiApp
from ouro.tui.composer.drafts import TuiInputDraftStore
from ouro.tui.composer.input import Composer
from ouro.tui.composer.popup import CommandPopup
from tests.input_facts import queued_input
from tests.tui.helpers import run_ready_app, wait_for_worker_group, wait_for_workers
from tests.tui.test_history_commands import application_at


def application_with_skills(home, *, prompt_policies=None):
    for name in ("reviewer", "writer"):
        path = home / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use {name}.\n---\nInstructions for {name}.\n",
            encoding="utf-8",
        )
    application = application_at(home, prompt_policies=prompt_policies)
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
        assert [item.description.split("  ")[0] for item in popup._arguments] == [
            f"{path.parent.name} · ouro.user" for path in paths
        ]
        assert composer.draft_content == InputContent(text="before after")
        await pilot.press("space", "down", "space", "enter")
        content = composer.input_content
        assert content.text == "before after"
        assert [(item.name, item.package) for item in content.skills] == [
            ("review", SkillPackageId(scope="ouro.user", folder=path.parent.name)) for path in paths
        ]
        assert [item.text_offset for item in content.skills] == [0, 0]
        assert not popup.display and app._controller.session_id is None
        composer.move_cursor(composer.document.end)
        await pilot.press("backspace")
        assert [item.package.folder for item in composer.input_content.skills] == [
            paths[0].parent.name
        ]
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
        installed = home / "skills" / "reviewer" / "SKILL.md"
        installed.parent.mkdir(parents=True)
        installed.write_text(
            "---\nname: reviewer\ndescription: Review code.\n---\nOriginal instructions.\n",
            encoding="utf-8",
        )
        read_directory = SkillDirectory.inspect
        reads = []

        def discover(directory, workspace, **kwargs):
            reads.append(True)
            return read_directory(directory, workspace, **kwargs)

        monkeypatch.setattr(SkillDirectory, "inspect", discover)
        composer = app.query_one(Composer)
        await pilot.press("@", *"skill", "enter")
        workers = [worker for worker in app.workers if worker.group == "skill-options"]
        await wait_for_workers(app, workers)
        await pilot.pause()
        assert [skill.location for skill in app._skill_picker.options.values()] == [str(installed)]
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


@pytest.mark.parametrize("discard", ("close", "switch_workspace"))
async def test_skill_menu_loading_keeps_composer_responsive_and_discards_stale_results(
    tmp_path, monkeypatch, discard
):
    app = OuroTuiApp(application=application_with_skills(tmp_path))
    async with run_ready_app(app) as pilot:
        read_directory = SkillDirectory.inspect
        started = threading.Event()
        release = threading.Event()

        def delayed_discovery(directory, workspace, **kwargs):
            if not started.is_set():
                started.set()
                assert release.wait(timeout=10)
            return read_directory(directory, workspace, **kwargs)

        monkeypatch.setattr(SkillDirectory, "inspect", delayed_discovery)
        try:
            composer = app.query_one(Composer)
            composer.load_text("draft")
            composer.move_cursor((0, 0))
            await pilot.press("@", *"skill", "enter")
            assert await asyncio.to_thread(started.wait, 3)
            await pilot.press(*"rev", "enter")
            assert app._skill_picker.loading
            assert app._controller.session_id is None
            if discard == "switch_workspace":
                project = tmp_path / "other-project"
                project.mkdir()
                await app._controller.set_workspace(str(project))
            else:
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


@pytest.mark.parametrize(("submit_key", "legacy"), [("enter", False), ("ctrl+g", True)])
async def test_mixed_references_survive_restart_and_form_one_complete_attachment_harness(
    tmp_path, monkeypatch, submit_key, legacy
):
    project = tmp_path / "project"
    roots = (tmp_path / "skills", project / ".ouro" / "skills")
    for root in roots:
        package = root / "review"
        package.mkdir(parents=True)
        (package / "SKILL.md").write_text(
            f"---\nname: review\ndescription: Review work.\n---\nRead from {root}.",
            encoding="utf-8",
        )

    def application():
        app = application_at(tmp_path)
        app.runtime.default_workspace = str(project)
        return app

    app = OuroTuiApp(application=application())
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        entries = sorted(await app._controller.skill_invocation_options(), key=lambda s: s.source)
        refs = [
            InputSkillReference(name=s.name, location=s.location)
            if legacy
            else InputSkillReference(name=s.name, package=s.identity)
            for s in entries
        ]
        files = []
        for directory in ("one", "two"):
            path = project / directory / "notes.txt"
            path.parent.mkdir()
            path.write_text(f"Contents from {directory}.", encoding="utf-8")
            files.append(InputFileReference(name=path.name, path=str(path), workspace=str(project)))
        composer.insert_elements((refs[0], files[0], refs[1], files[1]))
        composer.insert_plain_paste("inspect")
        original = composer.input_content
        display = composer.text
        await pilot.pause()
    drafts = TuiInputDraftStore(tmp_path)
    if legacy:
        saved = json.loads(drafts.path.read_text(encoding="utf-8"))
        for item in saved["welcome"]["skills"]:
            item.pop("package", None)
        drafts.path.write_text(json.dumps(saved), encoding="utf-8")
    assert drafts.load().content_for(None) == original

    restored = application()
    restarted = OuroTuiApp(application=restored)
    errors = []
    monkeypatch.setattr(restarted, "notify", lambda message, **kwargs: errors.append(message))
    async with run_ready_app(restarted) as pilot:
        composer = restarted.query_one(Composer)
        expected = InputContent.from_elements(
            "inspect",
            (
                InputSkillReference(name="review", package=entries[0].identity),
                files[0],
                InputSkillReference(name="review", package=entries[1].identity),
                files[1],
            ),
        )
        assert composer.input_content == expected and composer.text == display
        await pilot.press(submit_key)
        await wait_for_workers(
            restarted, [w for w in restarted.workers if w.group == "run"], timeout=10
        )
        await pilot.pause()
        assert not errors
        snapshot = restored.runtime.store.load_session(restarted._controller.session_id)
        [receipt] = [item for item in snapshot.messages if item.semantic_tag == "attachments"]
        assert receipt.role == "harness" and len(receipt.input_attachments) == 2
        for directory in ("one", "two"):
            assert f"Contents from {directory}." in receipt.text_content
        [body] = [item for item in snapshot.messages if item.role == "user"]
        assert body.text_content == "inspect"
        assert [item.package for item in body.skill_activations] == [s.identity for s in entries]
        assert [item.instructions for item in body.skill_activations] == [
            Path(s.location).read_text(encoding="utf-8") for s in entries
        ]
        assert len({item.path for item in body.input_attachments}) == 2
        await restarted._edit_message("#1")
        await pilot.pause()
        assert composer.input_content == expected
        assert "Edit Message" in composer.text


async def test_legacy_draft_binds_the_original_real_path_of_a_linked_package(tmp_path):
    import sys

    app = application_with_skills(tmp_path)
    external = tmp_path / "external/review"
    external.mkdir(parents=True)
    doc = external / "SKILL.md"
    doc.write_text(
        "---\nname: review\ndescription: Linked review.\n---\nFollow this.", encoding="utf-8"
    )
    link = tmp_path / "skills/team-review"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(external), str(link))
    else:
        link.symlink_to(external, target_is_directory=True)
    session = app.runtime.create_session(title="linked draft")
    drafts = TuiInputDraftStore(tmp_path)
    draft = InputContent(
        text="Use this", skills=(InputSkillReference(name="review", location=str(doc)),)
    )
    drafts.save(drafts.load().remember(session.session_id, draft))
    ui = OuroTuiApp(application=app, resume_session_id=session.session_id)
    async with run_ready_app(ui):
        (ref,) = ui.query_one(Composer).input_content.skills
        assert ref.package == SkillPackageId(scope="ouro.user", folder="team-review")


async def test_legacy_draft_keeps_unresolvable_references_editable(tmp_path, monkeypatch):
    app = application_at(tmp_path)
    session = app.runtime.create_session(workspace=tmp_path)
    documents = []
    for root in (tmp_path / "skills", tmp_path / ".ouro" / "skills"):
        doc = root / "review" / "SKILL.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(
            "---\nname: review\ndescription: Review code.\n---\nInstructions.", encoding="utf-8"
        )
        documents.append(doc)
    old_location = str(tmp_path / "removed" / "SKILL.md")
    legacy = InputContent.from_elements(
        "draft",
        (
            InputSkillReference(name="saved label", location=str(documents[0])),
            InputSkillReference(name="review"),
            InputSkillReference(name="review", location=old_location),
        ),
    )
    drafts = TuiInputDraftStore(tmp_path)
    drafts.save(drafts.load().remember(session.session_id, legacy))
    ui = OuroTuiApp(application=app, resume_session_id=session.session_id)
    notices = []
    monkeypatch.setattr(ui, "notify", lambda message, **kwargs: notices.append(str(message)))
    async with run_ready_app(ui) as pilot:
        composer = ui.query_one(Composer)
        rebound, ambiguous, missing = composer.input_content.skills
        assert rebound.package == SkillPackageId(scope="ouro.user", folder="review")
        assert rebound.name == "saved label" and rebound.location is None
        assert (ambiguous, missing) == legacy.skills[1:]
        assert any("ambiguous" in notice and old_location in notice for notice in notices)
        original = composer.input_content
        await pilot.press("enter")
        await wait_for_workers(ui, [w for w in ui.workers if w.group == "run"])
        assert composer.input_content == original
        assert not app.runtime.pending_user_inputs(session.session_id)
        composer.load_input(InputContent(text="draft", skills=(rebound,)))
        await pilot.press("enter")
        await wait_for_workers(ui, [w for w in ui.workers if w.group == "run"])
        (body,) = [
            m
            for m in app.runtime.store.load_session(session.session_id).messages
            if m.skill_activations
        ]
        assert [s.package for s in body.skill_activations] == [rebound.package]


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


@pytest.mark.parametrize("failure", ("disabled", "source_off", "missing", "bad_header", "policy"))
async def test_rejected_skill_submission_keeps_the_mixed_session_draft(tmp_path, failure):
    policies = PromptPolicyRegistry()
    if failure == "policy":

        def deny_writer(call):
            if call.skill_activation and call.skill_activation.name == "writer":
                return PromptPolicyDecision(action="deny", reason="Writer unavailable")
            return PromptPolicyDecision()

        policies.register(PromptPolicyRegistration("test", "review", deny_writer))
    application = application_with_skills(tmp_path, prompt_policies=policies)
    runtime = application.runtime
    session = runtime.create_session(title="draft")
    app = OuroTuiApp(application=application, resume_session_id=session.session_id)
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        refs = [
            InputSkillReference(name=entry.name, package=entry.identity)
            for entry in await app._controller.skill_invocation_options()
        ]
        path = tmp_path / "notes.txt"
        path.write_text("notes", encoding="utf-8")
        composer.insert_elements(
            (refs[0], InputFileReference(name=path.name, path=str(path)), refs[1])
        )
        composer.insert_plain_paste("task")
        original = composer.input_content
        target = tmp_path / "skills" / "writer" / "SKILL.md"
        if failure == "disabled":
            await app._controller.set_skill_enabled(refs[1].package, enabled=False)
        elif failure == "source_off":
            await app._controller.update_skill_discovery(granularities={"global": False})
        elif failure == "missing":
            target.unlink()
        elif failure == "bad_header":
            target.write_text("---\nname: writer\n---\n", encoding="utf-8")
        errors = []
        app.notify = lambda message, **kwargs: errors.append(str(message))
        await pilot.press("enter")
        await wait_for_workers(app, [w for w in app.workers if w.group == "run"], timeout=10)
        await pilot.pause()
        assert composer.input_content == original
        assert not runtime.pending_user_inputs(session.session_id)
        assert not runtime.store.load_session(session.session_id).messages
        expected = {
            "disabled": "ouro.user/writer",
            "source_off": "ouro.user/reviewer",
            "missing": "ouro.user/writer",
            "bad_header": "description",
            "policy": "Writer unavailable",
        }
        assert any(expected[failure] in error for error in errors)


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
                    name=name, package=SkillPackageId(scope="ouro.user", folder=name)
                )
                for name in ("reviewer", "writer")
            )
        )
        composer.insert_attachments(
            (InputFileReference(name="a.txt", path=str(tmp_path / "a.txt")),)
        )
        composer.insert_plain_paste("task")
        original = composer.input_content
        entries = await runtime.available_skills()
        activations = tuple(
            resolve_user_activation(SkillCatalog(skills=list(entries)), ref)
            for ref in original.skills
        )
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

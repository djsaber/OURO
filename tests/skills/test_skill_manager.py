from __future__ import annotations

import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest

from ouro.config.skills import SkillConfigManager
from ouro.core.errors import ConfigError, SkillManagementError
from ouro.local_configuration import build_local_configuration
from ouro.skills import SkillLoader, SkillManager, discover_skill_catalog
from ouro.skills import loader as skill_loader


def test_install_records_provenance_without_mutating_skill_md(tmp_path) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    source = tmp_path / "community" / "review"
    original = _write_skill(source, "review", "Review code.", "Original instructions.")

    result = SkillManager(home, cwd=workspace).install(str(source))

    target = home / "skills" / "review"
    assert result.action == "installed"
    assert result.skills[0].target == target.resolve()
    assert (target / "SKILL.md").read_text(encoding="utf-8") == original
    assert source.joinpath("SKILL.md").read_text(encoding="utf-8") == original
    record = SkillConfigManager(home).snapshot().config.installed[str(target)]
    assert record.source == str(source.resolve())
    assert record.target == str(target.resolve())
    assert "source" not in _frontmatter_text(target / "SKILL.md")


def test_discovery_and_install_management_use_independent_sources(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    manager = SkillManager(home, cwd=workspace)
    source = tmp_path / "source" / "local-review"
    _write_skill(source, "review", "Original.")
    target = manager.install(str(source)).skills[0].target
    external = workspace / ".agents" / "skills" / "external-review"
    _write_skill(external, "review", "External.")
    revised = _write_skill(source, "review", "Updated.")
    manager.update("review")
    assert (target / "SKILL.md").read_text(encoding="utf-8") == revised
    manager.remove("review")
    assert not target.exists() and (external / "SKILL.md").is_file()

    manager.config.config_path.write_text(
        json.dumps({"skills": {"installed": {"broken": {}}}}), encoding="utf-8"
    )
    assert [item.location for item in manager.directory()] == [str(external / "SKILL.md")]


def test_install_operations_only_require_valid_provenance(tmp_path):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    source = tmp_path / "source" / "review"
    _write_skill(source, "review", "Original.")
    config_path = manager.config.config_path
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps({"skills": {"max_depth": "invalid"}}), encoding="utf-8")

    installed = manager.install(str(source)).skills[0]
    changed = _write_skill(source, "review", "Revised.")
    manager.update("review")
    assert Path(installed.location).read_text(encoding="utf-8") == changed
    manager.remove(installed.location)
    assert not installed.target.exists()
    assert manager.config.load_raw()["skills"] == {"max_depth": "invalid"}


def test_workspace_install_from_the_package_itself_excludes_its_output(tmp_path, monkeypatch):
    package = tmp_path / "team-review"
    _write_skill(package, "review", "Team.")
    resource = package / "checklist.txt"
    resource.write_text("one", encoding="utf-8")
    manager = SkillManager(tmp_path / "home", cwd=package)
    monkeypatch.setattr("ouro.skills.manager._MAX_INSTALL_FILES", 2)
    target = manager.install(str(package), scope="workspace").skills[0].target
    resource.write_text("two", encoding="utf-8")
    manager.update(str(target / "SKILL.md"))
    assert {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()} == {
        "SKILL.md",
        "checklist.txt",
    }
    assert (target / "checklist.txt").read_text(encoding="utf-8") == "two"
    (package / "extra.txt").touch()
    with pytest.raises(SkillManagementError, match="exceeds 2 files"):
        manager.update(str(target / "SKILL.md"))
    assert not (target / "extra.txt").exists()


def test_install_collection_requires_selection_and_supports_all(tmp_path) -> None:
    source = tmp_path / "collection"
    _write_skill(source / "alpha", "alpha", "Alpha skill.")
    _write_skill(source / "beta", "beta", "Beta skill.")
    manager = SkillManager(tmp_path / "home", cwd=tmp_path / "workspace")

    with pytest.raises(SkillManagementError, match="multiple skills"):
        manager.install(str(source))

    result = manager.install(str(source), install_all=True)

    assert [skill.name for skill in result.skills] == ["alpha", "beta"]
    assert (tmp_path / "home" / "skills" / "alpha" / "SKILL.md").exists()
    assert (tmp_path / "home" / "skills" / "beta" / "SKILL.md").exists()


def test_update_reinstalls_from_recorded_source_and_remove_forgets_record(tmp_path) -> None:
    home = tmp_path / "home"
    source = tmp_path / "source" / "writer"
    _write_skill(source, "writer", "Write text.", "Version one.")
    manager = SkillManager(home, cwd=tmp_path / "workspace")
    manager.install(str(source))
    _write_skill(source, "writer", "Write text.", "Version two.")

    updated = manager.update("writer")

    assert updated.action == "updated"
    target = home / "skills" / "writer" / "SKILL.md"
    assert "Version two." in target.read_text(encoding="utf-8")

    removed = manager.remove("writer")

    assert removed.action == "removed"
    assert not target.parent.exists()
    assert not SkillConfigManager(home).snapshot().config.installed


def test_same_named_packages_keep_their_sources_and_conflict_only_at_the_target(tmp_path):
    source = tmp_path / "source"
    home = tmp_path / "home"
    team = source / "team-review"
    personal = source / "personal-review"
    _write_skill(team, "review", "Team review.", "Original team instructions.")
    original = _write_skill(personal, "review", "Personal review.", "My instructions.")
    manager = SkillManager(home, cwd=tmp_path)
    manager.install(str(source), install_all=True)
    team_doc = home / "skills" / team.name / "SKILL.md"
    personal_doc = home / "skills" / personal.name / "SKILL.md"

    with pytest.raises(SkillManagementError, match="ambiguous"):
        manager.remove("review", force=True)
    with pytest.raises(SkillManagementError, match="ambiguous"):
        manager.install(str(source), selector="review", force=True)
    replacement = _write_skill(team, "review", "Team review.", "Replacement team instructions.")
    with pytest.raises(SkillManagementError, match="target already exists"):
        manager.install(str(source), selector="team-review/SKILL.md")
    assert "Original team instructions." in team_doc.read_text(encoding="utf-8")
    manager.install(str(source), selector="team-review/SKILL.md", force=True)
    assert team_doc.read_text(encoding="utf-8") == replacement

    manager.set_enabled(str(team_doc), enabled=False)
    assert [skill.location for skill in manager.catalog().skills] == [str(personal_doc)]
    changed = _write_skill(team, "Team Review", "Revised team process.")
    manager.update(str(team_doc))
    assert team_doc.read_text(encoding="utf-8") == changed
    assert [skill.location for skill in manager.catalog().skills] == [str(personal_doc)]
    renamed = next(
        skill
        for skill in manager.catalog(include_disabled=True).skills
        if skill.name == "Team Review"
    )
    assert not renamed.enabled and renamed.location == str(team_doc)
    manager.remove(str(team_doc))
    assert not team_doc.exists()
    assert personal_doc.read_text(encoding="utf-8") == original
    assert list(manager.config.snapshot().config.installed) == [str(personal_doc.parent)]


def test_unpublished_packages_stay_private_and_failed_writes_restore_the_target(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    manager = SkillManager(home, cwd=tmp_path)
    source = tmp_path / "source" / "team-review"
    original = _write_skill(source, "review", "Team.", "Original.")
    target = manager.install(str(source)).skills[0].target
    manager.set_enabled(str(target / "SKILL.md"), enabled=False)
    before = manager.config.load_raw()
    collection = home / "skills" / ".ouro-skill-personal"
    hidden = collection / "packages" / ".personal" / "SKILL.md"
    _write_skill(hidden.parent, "review", "Personal.")
    _write_skill(source, "review", "Team.", "Replacement.")
    reader = SkillManager(home, cwd=tmp_path)
    copy = shutil.copytree
    seen = []
    with ThreadPoolExecutor(max_workers=1) as pool:

        def observe(point):
            paths = {s.location for s in pool.submit(reader.catalog).result().skills}
            assert paths == {str(hidden)}
            seen.append(point)

        def after_copy(src, stage, **kwargs):
            result = copy(src, stage, **kwargs)
            observe("staged")
            assert not pool.submit(SkillLoader(stage).load_metadata).result()
            return result

        def fail_install(_records):
            observe("replaced")
            raise OSError("record write failed")

        def fail_remove(_targets):
            observe("removed")
            raise OSError("record write failed")

        monkeypatch.setattr(shutil, "copytree", after_copy)
        monkeypatch.setattr(manager.config, "record_installs", fail_install)
        monkeypatch.setattr(manager.config, "forget_installs", fail_remove)
        with pytest.raises(OSError, match="record write failed"):
            manager.install(str(source), force=True)
        with pytest.raises(OSError, match="record write failed"):
            manager.remove(str(target / "SKILL.md"))
    assert seen == ["staged", "replaced", "removed"]
    assert (target / "SKILL.md").read_text(encoding="utf-8") == original
    assert manager.config.load_raw() == before
    assert set((home / "skills").iterdir()) == {target, collection}


def test_replacement_keeps_existing_target_when_backup_rename_fails(tmp_path, monkeypatch):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    source = tmp_path / "source" / "team-review"
    original = _write_skill(source, "review", "Original.")
    target = manager.install(str(source)).skills[0].target
    records = manager.config.load_raw()
    _write_skill(source, "review", "Replacement.")
    rename = Path.rename

    def fail_backup(path, destination):
        if path == target:
            raise PermissionError("target in use")
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", fail_backup)
    with pytest.raises(PermissionError, match="target in use"):
        manager.install(str(source), force=True)
    assert (target / "SKILL.md").read_text(encoding="utf-8") == original
    assert manager.config.load_raw() == records


@pytest.mark.parametrize("concurrent", ["replace", "remove", "unrelated"])
def test_pending_update_commits_only_to_its_selected_install(tmp_path, monkeypatch, concurrent):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    other = SkillManager(manager.home, cwd=tmp_path)
    source = tmp_path / "a" / "team-review"
    _write_skill(source, "review", "Original.")
    target = manager.install(str(source)).skills[0].target
    manifest = target / "SKILL.md"
    next_content = _write_skill(source, "review", "Updated.")
    rival = tmp_path / "b" / ("personal-review" if concurrent == "unrelated" else target.name)
    rival_content = _write_skill(rival, "review", "New source.")
    entered, resume = Event(), Event()
    resolve = manager._resolve_source

    @contextmanager
    def resolving(*args, **kwargs):
        with resolve(*args, **kwargs) as result:
            entered.set()
            assert resume.wait(10)
            yield result

    monkeypatch.setattr(manager, "_resolve_source", resolving)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(manager.update, str(manifest))
        try:
            assert entered.wait(10)
            if concurrent == "remove":
                other.remove(str(manifest))
            else:
                other.install(str(rival), force=True)
        finally:
            resume.set()
        if concurrent == "unrelated":
            assert pending.result().action == "updated"
            assert manifest.read_text(encoding="utf-8") == next_content
        else:
            with pytest.raises(SkillManagementError, match="installation changed"):
                pending.result()
    records = manager.config.snapshot().config.installed
    if concurrent == "remove":
        assert not manifest.exists() and not records
    else:
        rival_target = manager.home / "skills" / rival.name
        assert records[str(rival_target)].source == str(rival)
        assert (rival_target / "SKILL.md").read_text(encoding="utf-8") == rival_content


def test_update_restores_missing_target_from_its_install_record(tmp_path, monkeypatch):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    source = tmp_path / "team-review"
    body = _write_skill(source, "review", "Team.")
    target = manager.install(str(source)).skills[0].target
    (target / "SKILL.md").unlink()
    target.rmdir()
    _write_skill(manager.home / "skills" / "personal-review", "review", "Personal.")
    parsed = []
    parse = skill_loader.read_skill_metadata

    def track(location, **kwargs):
        parsed.append(Path(location))
        return parse(location, **kwargs)

    monkeypatch.setattr(skill_loader, "read_skill_metadata", track)
    manager.update(str(target / "SKILL.md"))
    assert (target / "SKILL.md").read_text(encoding="utf-8") == body
    assert parsed == [source / "SKILL.md"]


def test_legacy_install_record_and_disabled_name_survive_a_second_review(tmp_path):
    home = tmp_path / "home"
    source = tmp_path / "source"
    target = home / "skills" / "team-review"
    personal = home / "skills" / "personal-review"
    _write_skill(target, "review", "Team.")
    _write_skill(personal, "review", "Personal.")
    _write_skill(source / target.name, "review", "Updated team review.")
    _write_skill(source / personal.name, "review", "Upstream personal review.")
    manager = SkillManager(home, cwd=tmp_path)
    manager.config.config_path.parent.mkdir(parents=True)
    manager.config.config_path.write_text(
        json.dumps(
            {
                "skills": {
                    "disabled": ["review"],
                    "installed": {
                        "review": {
                            "source": str(source),
                            "target": str(target),
                            "scope": "user",
                            "selector": "review",
                        },
                        "superseded": {
                            "source": str(tmp_path / "previous-source"),
                            "target": str(target),
                            "scope": "user",
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    assert not manager.catalog().skills
    manager.config.update_discovery(enabled=False)
    manager.set_enabled(str(target / "SKILL.md"), enabled=True)
    manager.config.update_discovery(enabled=True)
    assert [entry.location for entry in manager.catalog().skills] == [str(target / "SKILL.md")]
    manager.set_enabled(str(target / "SKILL.md"), enabled=False)
    assert manager.config.snapshot().config.enabled_by_location == {}
    manager.update(str(target / "SKILL.md"))
    assert not manager.catalog().skills
    assert "Updated team review." in (target / "SKILL.md").read_text(encoding="utf-8")
    manager.remove(str(target / "SKILL.md"))
    assert (personal / "SKILL.md").exists() and not manager.config.snapshot().config.installed


def test_remove_refuses_external_skill_even_with_force(tmp_path) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    external = workspace / ".agents" / "skills" / "external"
    _write_skill(external, "external", "External skill.")
    manager = SkillManager(home, cwd=workspace)

    with pytest.raises(SkillManagementError, match="not managed"):
        manager.remove("external", force=True)

    assert external.exists()


def test_management_uses_the_same_path_for_policy_provenance_and_removal(tmp_path):
    facade = build_local_configuration(tmp_path / "home")
    source = tmp_path / "team-review"
    _write_skill(source, "review", "Team review.")
    installed = facade.install_skills(str(source)).skills[0]
    target = Path(installed.target)
    location = target / "SKILL.md"
    facade.set_skill_enabled(str(location), enabled=False)

    if sys.platform == "win32":
        renamed = target.with_name("Team-Review")
        target.rename(renamed)
        location = renamed / "SKILL.md"
    else:
        # An existing JSON record can spell the same directory with a dot component.
        config = facade.skills.config
        raw = config.load_raw()
        policy = raw["skills"]
        alias = f"{target.parent}/./{target.name}"
        policy["installed"][str(target)]["target"] = alias
        policy["enabled_by_location"] = {f"{alias}/SKILL.md": False}
        config.config_path.write_text(json.dumps(raw), encoding="utf-8")

    (listed,) = facade.skill_catalog(include_disabled=True).skills
    assert listed.managed and listed.can_toggle and not listed.enabled
    assert listed == facade.skill("review").skill
    assert facade.remove_skill(str(location)).skills[0].name == "review"
    assert not location.exists() and not facade.skill_policy().installed


def test_linked_install_target_preserves_its_sibling(tmp_path):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    personal = tmp_path / "source" / "personal"
    team = tmp_path / "source" / "team"
    original = _write_skill(personal, "review", "Personal review.")
    _write_skill(team, "review", "Team review.")
    sibling = manager.install(str(personal)).skills[0].target
    link = sibling.parent / team.name
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(sibling), str(link))
    else:
        link.symlink_to(sibling, target_is_directory=True)
    before = manager.config.load_raw()

    with pytest.raises(SkillManagementError, match="unsafe skill target"):
        manager.install(str(team), force=True)
    with pytest.raises(SkillManagementError, match="unsafe skill target"):
        manager.update(str(link / "SKILL.md"))
    with pytest.raises(SkillManagementError, match="unsafe skill target"):
        manager.remove(str(link / "SKILL.md"), force=True)

    assert (sibling / "SKILL.md").read_text(encoding="utf-8") == original
    assert manager.config.load_raw() == before


def test_catalog_for_a_linked_document_keeps_its_package_location(tmp_path):
    package = tmp_path / "linked"
    _write_skill(package, "review", "Team review.")
    manifest = package / "SKILL.md"
    source = manifest.rename(tmp_path / "instructions.md")
    try:
        manifest.symlink_to(source)
    except OSError:
        pytest.skip("file symlinks are unavailable")
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    assert manager.catalog(path=manifest) == manager.catalog(path=package)
    assert manager.catalog(path=manifest).skills[0].location == str(manifest)


@pytest.mark.parametrize(
    ("directory", "scope"), [("home/skills", "user"), ("workspace/.ouro/skills", "workspace")]
)
def test_removing_an_unrecorded_native_package_requires_force(tmp_path, directory, scope) -> None:
    package = tmp_path / directory / "review"
    _write_skill(package, "review", "Review a change.")
    manager = SkillManager(tmp_path / "home", cwd=tmp_path / "workspace")

    with pytest.raises(SkillManagementError, match="no Ouro install record"):
        manager.remove("review")
    removed = manager.remove("review", force=True)

    assert removed.skills[0].scope == scope
    assert not package.exists()


def test_remove_can_address_an_unindexable_package_but_only_an_actual_package(tmp_path):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    root = manager.home / "skills"
    draft = root / "draft" / "SKILL.md"
    draft.parent.mkdir(parents=True)
    draft.write_text("Unfinished instructions.", encoding="utf-8")
    with pytest.raises(SkillManagementError, match="no Ouro install record"):
        manager.remove(str(draft))
    assert manager.remove(str(draft), force=True).skills[0].name == "draft"
    assert not draft.parent.exists()
    folder = root / "collection"
    folder.mkdir()
    with pytest.raises(SkillManagementError, match="native skill not found"):
        manager.remove(str(folder / "SKILL.md"), force=True)
    assert folder.exists()


def test_forced_install_preserves_an_existing_regular_file(tmp_path):
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    source = tmp_path / "notes"
    _write_skill(source, "notes", "Notes.")
    target = manager.home / "skills" / "notes"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"Local file.")
    with pytest.raises(SkillManagementError, match="unsafe skill target"):
        manager.install(str(source), force=True)
    assert target.read_bytes() == b"Local file."
    assert not manager.config.snapshot().config.installed


def test_disable_and_enable_are_central_config_overrides(tmp_path) -> None:
    home = tmp_path / "home"
    source = home / "skills" / "pdf"
    _write_skill(source, "pdf", "Work with PDFs.")
    manager = SkillManager(home, cwd=tmp_path / "workspace")

    manager.set_enabled("pdf", enabled=False)

    assert discover_skill_catalog(home=home, cwd=manager.cwd).skills == []
    disabled = discover_skill_catalog(
        home=home,
        cwd=manager.cwd,
        include_disabled=True,
    ).skills
    assert disabled[0].enabled is False
    config = json.loads((home / "config" / "config.json").read_text(encoding="utf-8"))
    assert config["skills"]["enabled_by_location"] == {str(source / "SKILL.md"): False}

    manager.set_enabled("pdf", enabled=True)

    assert discover_skill_catalog(home=home, cwd=manager.cwd).skills[0].enabled is True


def test_discovery_source_updates_are_sparse_and_atomic(tmp_path) -> None:
    manager = SkillConfigManager(tmp_path)

    disabled = manager.update_discovery(
        enabled=True,
        source_updates={"ouro.user": False, "codex.user": False},
    ).config

    assert disabled.enabled is True
    assert disabled.disabled_sources == {"ouro.user", "codex.user"}
    raw = json.loads((tmp_path / "config" / "config.json").read_text(encoding="utf-8"))
    assert raw["skills"]["disabled_sources"] == ["codex.user", "ouro.user"]

    enabled = manager.update_discovery(
        source_updates={"ouro.user": True, "codex.user": True}
    ).config

    assert enabled.disabled_sources == set()
    raw = json.loads((tmp_path / "config" / "config.json").read_text(encoding="utf-8"))
    assert "disabled_sources" not in raw["skills"]

    before = (tmp_path / "config" / "config.json").read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown skill discovery source"):
        manager.update_discovery(source_updates={"unknown.user": False})
    assert (tmp_path / "config" / "config.json").read_text(encoding="utf-8") == before


def test_unindexable_skill_reports_why_install_cannot_publish_it(tmp_path) -> None:
    invalid = tmp_path / "invalid"
    invalid.mkdir()
    (invalid / "SKILL.md").write_text(
        """---
name: invalid
---
Missing description.
""",
        encoding="utf-8",
    )

    home = tmp_path / "home"
    manager = SkillManager(home)
    result = manager.catalog(path=invalid)

    assert not result.skills
    assert any(item.code == "missing_description" for item in result.diagnostics)
    with pytest.raises(SkillManagementError, match="frontmatter description") as error:
        manager.install(str(invalid))
    assert str(invalid / "SKILL.md") in str(error.value)
    assert not (home / "skills" / invalid.name).exists()


@pytest.mark.parametrize("subdirectory", ["", "skills/git-skill"])
def test_git_install_uses_the_source_folder_name(tmp_path, subdirectory) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    repository = tmp_path / "repository"
    skill = repository / subdirectory
    _write_skill(skill, "git-skill", "Installed from git.")
    subprocess.run([git, "init", str(repository)], check=True, capture_output=True)
    subprocess.run(
        [git, "-C", str(repository), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        [git, "-C", str(repository), "config", "user.name", "Test"],
        check=True,
    )
    subprocess.run([git, "-C", str(repository), "add", "."], check=True)
    subprocess.run(
        [git, "-C", str(repository), "commit", "-m", "skill"],
        check=True,
        capture_output=True,
    )
    source = repository.as_uri() + (f"#{subdirectory}" if subdirectory else "")

    result = SkillManager(tmp_path / "home").install(source)

    assert result.skills[0].name == "git-skill"
    assert (tmp_path / "home" / "skills" / skill.name / "SKILL.md").exists()
    assert (
        SkillConfigManager(tmp_path / "home")
        .snapshot()
        .config.installed[str(result.skills[0].target)]
        .source
        == source
    )


def _write_skill(
    root: Path,
    name: str,
    description: str,
    body: str = "Instructions.",
) -> str:
    root.mkdir(parents=True, exist_ok=True)
    content = f"""---
name: {name}
description: {description}
---
{body}
"""
    (root / "SKILL.md").write_text(content, encoding="utf-8")
    return content


def _frontmatter_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---", 2)[1]

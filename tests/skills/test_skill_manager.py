from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ouro.config.skills import SkillConfigManager
from ouro.core.errors import ConfigError
from ouro.core.input_content import SkillPackageId
from ouro.local_configuration import build_local_configuration
from ouro.skills import SkillDirectory


def test_package_preference_survives_source_toggle_and_document_rename(tmp_path):
    home = tmp_path / "home"
    target = home / "skills" / "team-review"
    personal = home / "skills" / "personal-review"
    _write_skill(target, "review", "Team.")
    _write_skill(personal, "review", "Personal.")
    manager = build_local_configuration(home, workspace=tmp_path).skills
    manager.set_enabled(SkillPackageId(scope="ouro.user", folder="team-review"), enabled=False)
    manager.policy(domains={"ouro": False})
    assert not manager.catalog().skills
    _write_skill(target, "renamed", "Team.")
    manager.policy(domains={"ouro": True})
    assert [item.identity.folder for item in manager.catalog().skills] == ["personal-review"]
    target.rename(target.with_name("new-folder"))
    assert {item.identity.folder for item in manager.catalog().skills} == {
        "new-folder",
        "personal-review",
    }


def test_management_recognizes_equivalent_document_paths(tmp_path):
    facade = build_local_configuration(tmp_path / "home")
    target = facade.skills.config.root / "skills" / "team-review"
    _write_skill(target, "review", "Team review.")
    location = target / "SKILL.md"
    identity = SkillPackageId(scope="ouro.user", folder="team-review")
    facade.skills.set_enabled(identity, enabled=False)

    if sys.platform == "win32":
        renamed = target.with_name("Team-Review")
        target.rename(renamed)
        location = renamed / "SKILL.md"
    else:
        location = Path(f"{target.parent}/./{target.name}/SKILL.md")

    (listed,) = facade.skills.catalog(include_disabled=True).skills
    assert not listed.enabled
    assert listed == facade.skills.show(identity).skill
    assert facade.skills.set_enabled(
        SkillPackageId(scope="ouro.user", folder=location.parent.name), enabled=True
    ).skill.enabled
    assert facade.skills.show(identity).skill.enabled


def test_catalog_for_a_linked_document_keeps_its_package_location(tmp_path):
    package = tmp_path / "linked"
    _write_skill(package, "review", "Team review.")
    manifest = package / "SKILL.md"
    source = manifest.rename(tmp_path / "instructions.md")
    try:
        manifest.symlink_to(source)
    except OSError:
        pytest.skip("file symlinks are unavailable")
    manager = build_local_configuration(tmp_path / "home", workspace=tmp_path).skills
    assert manager.validate(path=manifest) == manager.validate(path=package)
    assert manager.validate(path=manifest).skills[0].location == str(manifest)


def test_disable_and_enable_are_central_config_overrides(tmp_path) -> None:
    home = tmp_path / "home"
    source = home / "skills" / "pdf"
    _write_skill(source, "pdf", "Work with PDFs.")
    manager = build_local_configuration(home, workspace=tmp_path / "workspace").skills

    manager.set_enabled(SkillPackageId(scope="ouro.user", folder="pdf"), enabled=False)

    assert SkillDirectory(home).inspect(manager.workspace, include_disabled=False)[1].skills == []
    disabled = SkillDirectory(home).inspect(manager.workspace, include_disabled=True)[1].skills
    assert disabled[0].enabled is False
    config = json.loads((home / "config" / "config.json").read_text(encoding="utf-8"))
    assert config["skills"]["disabled_packages"] == [{"scope": "ouro.user", "folder": "pdf"}]

    manager.set_enabled(SkillPackageId(scope="ouro.user", folder="pdf"), enabled=True)

    assert (
        SkillDirectory(home).inspect(manager.workspace, include_disabled=False)[1].skills[0].enabled
        is True
    )


def test_newly_discovered_packages_are_enabled_without_writing_defaults(tmp_path):
    manager = build_local_configuration(tmp_path, workspace=tmp_path / "project").skills
    assert all(manager.policy().domains.values()) and all(manager.policy().granularities.values())
    assert not manager.catalog().skills
    _write_skill(tmp_path / "skills" / "one", "review", "One")
    (first,) = manager.catalog().skills
    assert first.enabled and not manager.config.config_path.exists()
    manager.set_enabled(first.identity, enabled=False)
    before = manager.config.config_path.read_bytes()
    _write_skill(tmp_path / "skills" / "two", "review", "Two")
    assert {
        s.identity.folder: s.enabled for s in manager.catalog(include_disabled=True).skills
    } == {
        "one": False,
        "two": True,
    }
    assert [s.identity.folder for s in manager.catalog().skills] == ["two"]
    assert manager.config.config_path.read_bytes() == before


def test_discovery_source_updates_are_sparse_and_atomic(tmp_path) -> None:
    manager = SkillConfigManager(tmp_path)

    disabled = manager.update_loading(domains={"ouro": False}, granularities={"project": False})
    assert disabled.disabled_domains == {"ouro"}
    assert disabled.disabled_granularities == {"project"}
    assert manager.load_raw()["skills"] == {
        "disabled_domains": ["ouro"],
        "disabled_granularities": ["project"],
    }
    manager.update_loading(domains={"ouro": True}, granularities={"project": True})
    assert manager.load_raw()["skills"] == {}
    before = manager.config_path.read_bytes()
    with pytest.raises(ConfigError, match="unknown skill loading switch"):
        build_local_configuration(tmp_path).skills.policy(
            domains={"ouro": False}, granularities={"unknown": False}
        )
    assert manager.config_path.read_bytes() == before


def test_validating_a_root_checks_conflicting_declarations_in_the_same_scope(tmp_path):
    from ouro.application.configuration.skills import SkillManagement
    from ouro.skills import SkillPackage

    root = tmp_path / "skills"
    _write_skill(root / "review", "review", "Local.")
    extra = tmp_path / "declared/review"
    _write_skill(extra, "review", "Conflicting.")
    _write_skill(extra.parent / "other", "other", "Unrelated.")
    directory = SkillDirectory(
        tmp_path,
        packages=(
            SkillPackage(extra, "ouro.user"),
            SkillPackage(extra.parent / "other", "ouro.user"),
        ),
    )
    result = SkillManagement(directory, None).validate(path=root)
    assert not result.valid and not result.skills
    (issue,) = result.diagnostics
    assert issue.code == "conflicting_package" and str(extra) in issue.message


def test_management_reports_a_directory_named_skill_md_without_hiding_valid_packages(tmp_path):
    root = tmp_path / "skills"
    _write_skill(root / "valid", "valid", "Works.")
    invalid = root / "bad/SKILL.md"
    invalid.mkdir(parents=True)
    catalog = build_local_configuration(tmp_path).skills.catalog()
    assert [skill.name for skill in catalog.skills] == ["valid"]
    (issue,) = catalog.diagnostics
    assert issue.path == str(invalid) and "regular file" in issue.message


def test_unindexable_skill_reports_location_and_reason(tmp_path) -> None:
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
    manager = build_local_configuration(home).skills
    result = manager.validate(path=invalid)

    assert not result.skills
    assert any(item.code == "missing_description" for item in result.diagnostics)
    assert result.diagnostics[0].path == str(invalid / "SKILL.md")


def test_concurrent_package_toggles_and_failed_write_preserve_preferences(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from ouro.config.file import JsonConfigFile

    manager = build_local_configuration(tmp_path).skills
    for name in ("one", "two"):
        _write_skill(tmp_path / "skills" / name, "same", name)
    (one, two) = manager.catalog().skills
    barrier = Barrier(2)

    def disable(location):
        barrier.wait(timeout=10)
        build_local_configuration(tmp_path).skills.set_enabled(location, enabled=False)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(disable, (one.identity, two.identity)))
    assert manager.config.discovery().disabled_packages == {one.identity, two.identity}
    before = manager.config.config_path.read_bytes()

    def fail(file, raw):
        raise ConfigError("injected write failure")

    monkeypatch.setattr(JsonConfigFile, "_write_unlocked", fail)
    with pytest.raises(ConfigError, match="write failure"):
        manager.set_enabled(one.identity, enabled=True)
    assert manager.config.config_path.read_bytes() == before
    assert not manager.catalog().skills


def test_same_folder_in_each_workspace_and_user_scope_toggles_independently(tmp_path):
    a, b, home = (tmp_path / name for name in ("A", "B", "home"))
    for root in (home, a / ".ouro", b / ".ouro"):
        _write_skill(root / "skills/review", "same", "Review.")
    manager_a, manager_b = (build_local_configuration(home, workspace=w).skills for w in (a, b))
    project = next(s for s in manager_b.catalog().skills if s.source == "workspace")
    manager_b.set_enabled(project.identity, enabled=False)
    assert {s.source for s in manager_a.catalog().skills} == {"user", "workspace"}
    assert [s.source for s in manager_b.catalog().skills] == ["user"]
    assert (
        len(
            {
                s.identity
                for m in (manager_a, manager_b)
                for s in m.catalog(include_disabled=True).skills
            }
        )
        == 3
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

import json
import sys

import pytest

from ouro.config.skills import SkillConfigManager
from ouro.core.errors import ConfigError
from ouro.core.state import SessionRecord
from ouro.local_configuration import build_local_configuration
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.sessions.backends.sqlite.store import SQLiteSessionStore
from ouro.skills import default_skill_roots
from ouro_upgrade.engine import upgrade


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_upgrade_preserves_existing_skill_preferences_and_reports_scope(
    tmp_path, monkeypatch, backend
):
    home = tmp_path / "home"
    workspace = tmp_path / "project"
    future = tmp_path / "future"
    monkeypatch.chdir(tmp_path)
    store = (
        LocalSessionStore(home)
        if backend == "files"
        else SQLiteSessionStore(home / "sessions.sqlite3")
    )
    store.initialize()
    store.create_session(SessionRecord(session_id="ses_skills", workspace=str(workspace)))

    def package(root, folder):
        document = root / folder / "SKILL.md"
        document.parent.mkdir(parents=True)
        document.write_text(
            "---\nname: review\ndescription: Review notes.\n---\n", encoding="utf-8"
        )
        return document

    personal = package(home / "skills", "review")
    project = package(workspace / ".ouro/skills", "review")
    third = package(workspace / ".codex/skills", "notes")
    package(future / ".codex/skills", "notes")
    shared = package(home / "shared", "shared")
    missing = tmp_path / "unknown" / "gone" / "SKILL.md"
    path = home / "config/config.json"
    path.parent.mkdir(exist_ok=True)
    original = json.dumps(
        {
            "unrelated": 7,
            "skills": {
                "disabled": ["review", "absent"],
                "enabled_by_location": {str(personal): True, str(missing): False},
                "disabled_sources": ["codex.workspace"],
                "paths": [
                    {"path": "shared", "enabled": False},
                    {"path": "skills", "enabled": False},
                ],
            },
        }
    ).encode()
    path.write_bytes(original)
    with pytest.raises(ConfigError, match="ouro-upgrade"):
        SkillConfigManager(home).discovery()
    check = upgrade(home, session_backend=backend, check=True)
    assert check["status"] == "upgrade_required"
    assert path.read_bytes() == original
    report = upgrade(home, session_backend=backend)
    details = report["skill_preferences"]
    assert str(workspace) in details["workspaces"]
    assert details["unmatched_locations"] == [str(missing)]
    assert details["unmatched_names"] == ["absent"]
    assert {item["path"] for item in details["loading"]["removed_path_declarations"]} == {
        "shared",
        "skills",
    }
    assert check["skill_preferences"] == details
    assert any(
        p.read_bytes() == original for p in (home / report["backup"]).iterdir() if p.is_file()
    )
    config = json.loads(path.read_bytes())
    assert config["unrelated"] == 7
    assert config["skills"]["paths"] == []
    assert upgrade(home, session_backend=backend)["status"] == "current"
    manager = build_local_configuration(home, workspace=workspace).skills
    assert {s.location for s in manager.catalog().skills} == {str(personal)}
    assert {s.location for s in manager.catalog(include_disabled=True).skills} == {
        str(personal),
        str(project),
    }
    roots = default_skill_roots(home=home, cwd=workspace)
    assert shared.parent.parent not in {r.path for r in roots}
    assert not next(r for r in roots if r.path == third.parent.parent).enabled
    new_project = build_local_configuration(home, workspace=future).skills
    assert [s.location for s in new_project.catalog().skills] == [str(personal)]
    manager.policy(domains={"codex": True})
    assert not next(
        s for s in manager.catalog(include_disabled=True).skills if s.location == str(third)
    ).enabled
    assert {s.identity.folder for s in new_project.catalog().skills} == {"notes", "review"}


def test_upgrade_maps_old_scan_switches_to_domains(tmp_path):
    path = tmp_path / "config/config.json"
    path.parent.mkdir()
    raw = {
        "skills": {
            "scan_agents": True,
            "scan_codex": False,
            "scan_claude": False,
            "scan_copilot": False,
            "scan_github": True,
        },
        "other": 4,
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert upgrade(tmp_path, check=True)["status"] == "upgrade_required"
    assert json.loads(path.read_bytes()) == raw
    upgrade(tmp_path)
    assert json.loads(path.read_bytes()) == {
        "skills": {"disabled_domains": ["claude", "codex"]},
        "other": 4,
    }
    assert upgrade(tmp_path, check=True)["status"] == "current"
    policy = SkillConfigManager(tmp_path).discovery()
    assert not policy.loads("codex", "project") and policy.loads("agents", "global")


def test_old_discovery_off_applies_to_new_workspaces(tmp_path, monkeypatch):
    home, workspace = tmp_path / "home", tmp_path / "known"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    config = home / "config/config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"skills":{"enabled":false}}', encoding="utf-8")
    upgrade(home)
    roots = default_skill_roots(home=home, cwd=workspace)
    assert roots and all(not r.enabled for r in roots)
    policy = SkillConfigManager(home).discovery()
    assert policy.disabled_granularities == {"global", "project"}
    assert all(not r.enabled for r in default_skill_roots(home=home, cwd=tmp_path / "new"))


def test_scoped_switches_convert_without_workspace_history_and_preserve_package_ids(tmp_path):
    from ouro.config.skills import SkillDiscoveryConfig
    from ouro.skills.models import directory_scope

    home, existing, future = (tmp_path / name for name in ("home", "existing", "future"))
    config = home / "config/config.json"
    config.parent.mkdir(parents=True)
    roots = default_skill_roots(home=home, cwd=existing, config=SkillDiscoveryConfig())
    project = next(r.scope for r in roots if r.source_id == "codex.workspace")
    custom = directory_scope(existing / "team", "workspace", "configured", existing)
    selectors = [project, custom, *(r.scope for r in roots if r.source == "user")]
    preserved = [{"scope": project, "folder": "review"}]
    raw = {
        "skills": {
            "disabled_scopes": selectors,
            "disabled_packages": preserved,
            "paths": [{"path": "team", "source": "workspace"}, "shared"],
        }
    }
    config.write_text(json.dumps(raw), encoding="utf-8")
    preview = upgrade(home, check=True)["skill_preferences"]
    assert preview["workspaces"] == []
    assert preview["loading"]["legacy_disabled_sources"] == sorted(selectors)
    assert preview["loading"]["unmatched_sources"] == []
    assert preview["loading"]["expanded_exclusions"] == ["codex.workspace"]
    assert json.loads(config.read_bytes()) == raw
    assert upgrade(home)["skill_preferences"] == preview
    assert json.loads(config.read_bytes())["skills"] == {
        "disabled_domains": ["codex"],
        "disabled_granularities": ["global"],
        "paths": ["shared"],
        "disabled_packages": preserved,
    }
    for workspace in (existing, future):
        enabled = {r.source_id for r in default_skill_roots(home=home, cwd=workspace) if r.enabled}
        assert enabled == {"ouro.workspace", "agents.workspace", "claude.workspace"}
    assert upgrade(home)["status"] == "current"


def test_disabled_plugin_scope_becomes_package_preferences(tmp_path, capsys):
    from pathlib import Path

    from ouro.cli.main import main

    source = Path(__file__).resolve().parents[2] / "examples/plugins/declarative-skill"
    assert main(["plugin", "install", str(source), "--home", str(tmp_path), "--json"]) == 0
    capsys.readouterr()
    plugin_id = json.loads((source / ".ouro-plugin/plugin.json").read_text("utf-8"))["plugin_id"]
    scope = f"plugin:{plugin_id}"
    config = tmp_path / "config/config.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"skills": {"disabled_scopes": [scope, "plugin:uninstalled"]}}))
    report = upgrade(tmp_path)["skill_preferences"]
    assert report["loading"]["unmatched_sources"] == ["plugin:uninstalled"]
    assert report["loading"]["plugin_scopes_converted_to_packages"] == [scope]
    assert json.loads(config.read_bytes())["skills"] == {
        "disabled_packages": [{"scope": scope, "folder": "daily-review"}],
    }


def test_invalid_legacy_path_list_preserves_shared_configuration(tmp_path):
    path = tmp_path / "config/config.json"
    path.parent.mkdir()
    original = b'{"unrelated":17,"skills":{"disabled":["review"],"paths":"folder"}}'
    path.write_bytes(original)
    report = upgrade(tmp_path, isolate_failures=True)
    assert report["status"] == "partial"
    (failure,) = report["failures"]
    assert failure["unit"]["identity"] == "config/config.json"
    assert not failure["discardable"]
    assert path.read_bytes() == original


def test_old_resolved_location_maps_to_the_linked_package_folder(tmp_path):
    home = tmp_path / "home"
    package = tmp_path / "external"
    package.mkdir()
    original = package / "SKILL.md"
    original.write_text("---\nname: review\ndescription: Review notes.\n---\n", encoding="utf-8")
    link = home / "skills" / "local-review"
    link.parent.mkdir(parents=True)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(package), str(link))
    else:
        link.symlink_to(package, target_is_directory=True)
    config = home / "config/config.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps({"skills": {"enabled_by_location": {str(original): False}}}), "utf-8"
    )
    report = upgrade(home)
    assert report["skill_preferences"]["unmatched_locations"] == []
    manager = build_local_configuration(home, workspace=None).skills
    assert not manager.catalog().skills
    (entry,) = manager.catalog(include_disabled=True).skills
    assert (entry.identity.scope, entry.identity.folder) == ("ouro.user", "local-review")
    manager.set_enabled(entry.identity, enabled=True)
    assert manager.catalog().skills[0].location == str(link / "SKILL.md")

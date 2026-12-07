from __future__ import annotations

import json
from pathlib import Path

import pytest

from ouro.cli.main import main


def test_skill_management_cli_lifecycle(tmp_path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / ".ouro" / "skills" / "writer"
    _write_skill(source, "writer", "Write text.", "Version one.")
    monkeypatch.chdir(workspace)

    assert main(["skills", "roots", "--home", str(home), "--json"]) == 0
    roots = json.loads(capsys.readouterr().out)["roots"]
    scope = next(root["scope"] for root in roots if root["path"] == str(source.parent))

    assert (
        main(["skills", "disable", "writer", "--scope", scope, "--home", str(home), "--json"]) == 0
    )
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["action"] == "disabled"

    assert main(["skills", "show", "writer", "--scope", scope, "--home", str(home), "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["skill"]["enabled"] is False

    assert main(["skills", "list", "--home", str(home), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["skills"][0]["enabled"] is False
    assert "managed" not in listed["skills"][0] and "install" not in listed["skills"][0]

    assert main(["skills", "validate", "--home", str(home), "--json"]) == 0
    (configured_skill,) = json.loads(capsys.readouterr().out)["skills"]
    assert configured_skill["location"] == shown["skill"]["location"]
    assert configured_skill["enabled"] is False

    assert (
        main(["skills", "enable", "writer", "--scope", scope, "--home", str(home), "--json"]) == 0
    )
    capsys.readouterr()

    _write_skill(source, "writer", "Write text.", "Version two.")
    assert main(["skills", "show", "writer", "--scope", scope, "--home", str(home), "--json"]) == 0
    assert "Version two." in json.loads(capsys.readouterr().out)["skill"]["content"]

    assert main(["skills", "validate", str(source), "--home", str(home), "--json"]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["valid"] is True

    assert (source / "SKILL.md").is_file()


def test_bare_folder_selects_only_the_user_package(tmp_path, capsys):
    for folder in ("one", "two"):
        _write_skill(tmp_path / "skills" / folder, "review", folder)
    options = ["--home", str(tmp_path), "--json"]
    assert main(["skills", "disable", "review", *options]) == 1
    assert "ouro.user/review" in json.loads(capsys.readouterr().out)["error"]
    assert main(["skills", "disable", "two", *options]) == 0
    capsys.readouterr()
    assert main(["skills", "list", "--all", *options]) == 0
    states = {
        item["identity"]["folder"]: item["enabled"]
        for item in json.loads(capsys.readouterr().out)["skills"]
    }
    assert states == {"one": True, "two": False}


def test_selected_document_can_be_read_and_toggled_with_unrelated_invalid_install(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"

    def run(command, location):
        assert main(["skills", command, location, "--home", str(home), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    source = home / "skills" / "team"
    _write_skill(source, "review", "team")
    _write_skill(home / "skills" / "personal", "review", "personal")
    config = home / "config" / "config.json"
    config.parent.mkdir(parents=True)
    raw = {
        "skills": {
            "installed": {"obsolete": {}},
            "paths": [{"path": str(home / "skills"), "source": "workspace"}],
        }
    }
    config.write_text(json.dumps(raw), encoding="utf-8")
    shown = run("show", "team")["skill"]
    assert (shown["description"], shown["source"]) == ("team", "user")
    assert run("disable", "team")["skills"][0]["scope"] == "ouro.user"
    assert run("show", "team")["skill"]["enabled"] is False
    assert run("show", "personal")["skill"]["enabled"] is True
    run("enable", "team")
    assert run("show", "team")["skill"]["enabled"] is True


def test_prompt_counts_only_the_packages_listed_for_the_model(tmp_path, capsys):
    user_only = tmp_path / "skills" / "team-review"
    model_only = tmp_path / "skills" / "personal-review"
    for folder, flag in (
        (user_only, "disable-model-invocation: true"),
        (model_only, "user-invocable: false"),
    ):
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: review\ndescription: {folder.name}\n{flag}\n---\n", encoding="utf-8"
        )
    options = ["skills", "prompt", "--home", str(tmp_path), "--json"]
    assert main(options) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["skill_count"] == 2
    for folder in (model_only, user_only):
        assert str(folder / "SKILL.md") in preview["prompt"]
    assert main(["skills", "disable", user_only.name, "--home", str(tmp_path)]) == 0
    capsys.readouterr()
    (model_only / "SKILL.md").unlink()
    assert main(options) == 0
    assert json.loads(capsys.readouterr().out)["skill_count"] == 0


def test_same_folder_in_two_scopes_can_be_selected_by_scope(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    options = ["--home", str(home), "--json"]
    for scope, root in (("workspace", workspace / ".ouro"), ("user", home)):
        _write_skill(
            root / "skills" / "review", "review", f"{scope} notes", f"{scope} instructions"
        )

    assert main(["skills", "list", *options]) == 0
    skills = json.loads(capsys.readouterr().out)["skills"]
    assert {item["source"] for item in skills} == {"workspace", "user"}
    assert main(["skills", "show", "review", *options]) == 0
    assert json.loads(capsys.readouterr().out)["skill"]["source"] == "user"
    for skill in skills:
        scope = skill["identity"]["scope"]
        assert main(["skills", "show", "review", "--scope", scope, *options]) == 0
        shown = json.loads(capsys.readouterr().out)["skill"]
        assert shown["content"].strip().endswith(f"{skill['source']} instructions")
    workspace_scope = next(s["identity"]["scope"] for s in skills if s["source"] == "workspace")
    assert main(["skills", "disable", "review", "--scope", workspace_scope, *options]) == 0
    capsys.readouterr()
    for flag in ("--disable-granularity", "--enable-granularity"):
        assert main(["config", "skills", flag, "project", *options]) == 0
        capsys.readouterr()
    assert main(["skills", "list", "--all", *options]) == 0
    assert {s["source"]: s["enabled"] for s in json.loads(capsys.readouterr().out)["skills"]} == {
        "user": True,
        "workspace": False,
    }

    assert main(["skills", "enable", "review", "--scope", workspace_scope, *options]) == 0
    capsys.readouterr()
    assert main(["skills", "disable", "review", *options]) == 0
    capsys.readouterr()
    assert main(["skills", "list", "--enabled-only", *options]) == 0
    (visible,) = json.loads(capsys.readouterr().out)["skills"]
    assert visible["identity"]["scope"] == workspace_scope

    user_package = home / "skills" / "review"
    user_package.rename(user_package.with_name("renamed-folder"))
    assert main(["skills", "disable", "review", *options]) == 1
    assert "ouro.user/review" in json.loads(capsys.readouterr().out)["error"]
    assert main(["skills", "show", "review", "--scope", workspace_scope, *options]) == 0
    assert json.loads(capsys.readouterr().out)["skill"]["enabled"]


@pytest.mark.parametrize("isolated", [False, True])
def test_skill_cli_respects_user_scope_from_profile_directory(
    tmp_path, monkeypatch, capsys, isolated
) -> None:
    profile = tmp_path / "profile"
    default_home = profile / ".ouro"
    home = tmp_path / "isolated" if isolated else default_home
    _write_skill(default_home / "skills" / "original", "original", "Personal skill.")
    for origin in ("agents", "claude", "codex", "copilot"):
        _write_skill(profile / f".{origin}" / "skills" / origin, origin, "Shared user skill.")
    _write_skill(home / "skills" / "selected", "selected", "Selected home skill.")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    monkeypatch.chdir(profile)

    assert main(["skills", "list", "--home", str(home), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)

    expected = ["agents", "claude", "codex"]
    expected.extend(["selected"] if isolated else ["original", "selected"])
    assert [(skill["name"], skill["source"]) for skill in listed["skills"]] == [
        (name, "user") for name in expected
    ]


def test_plugin_scope_uses_active_declarations_and_keeps_package_preference(tmp_path, capsys):
    import shutil

    source = tmp_path / "plugin"
    example = Path(__file__).resolve().parents[2] / "examples/plugins/declarative-skill"
    shutil.copytree(example, source)
    manifest = source / ".ouro-plugin/plugin.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["contributes"]["skills"].append({"id": "missing", "path": "./missing"})
    manifest.write_text(json.dumps(data), encoding="utf-8")
    plugin_id = data["plugin_id"]
    scope = f"plugin:{plugin_id}"
    home = tmp_path / "home"

    def run(*args):
        assert main([*args, "--home", str(home), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    run("plugin", "install", str(source))
    assert not run("skills", "roots", "--scope", scope)["roots"]
    run("plugin", "enable", plugin_id)
    roots = run("skills", "roots", "--scope", scope)["roots"]
    assert {Path(r["path"]).name for r in roots} == {"daily-review", "missing"}
    listed = run("skills", "list", "--scope", scope)
    assert [s["identity"]["folder"] for s in listed["skills"]] == ["daily-review"]
    (issue,) = listed["diagnostics"]
    assert issue["scope"] == scope and Path(issue["path"]).parent.name == "missing"
    run("skills", "disable", "daily-review", "--scope", scope)
    run("config", "skills", "--disable-granularity", "global", "--disable-granularity", "project")
    assert all(r["enabled"] for r in run("skills", "roots", "--scope", scope)["roots"])
    assert not run("skills", "show", "daily-review", "--scope", scope)["skill"]["enabled"]
    assert run("skills", "prompt", "--scope", scope)["skill_count"] == 0
    run("skills", "enable", "daily-review", "--scope", scope)
    assert run("skills", "prompt", "--scope", scope)["skill_count"] == 1


def test_validating_one_conflicting_plugin_path_reports_both_locations(tmp_path, capsys):
    import shutil

    source = tmp_path / "source"
    example = Path(__file__).resolve().parents[2] / "examples/plugins/declarative-skill"
    shutil.copytree(example, source)
    manifest = source / ".ouro-plugin/plugin.json"
    data = json.loads(manifest.read_text("utf-8"))
    data["contributes"]["skills"].append({"id": "other", "path": "./other/daily-review"})
    _write_skill(source / "other/daily-review", "other", "Another package.")
    manifest.write_text(json.dumps(data), "utf-8")
    scope = f"plugin:{data['plugin_id']}"
    options = ["--home", str(tmp_path / "home"), "--json"]
    assert main(["plugin", "install", str(source), *options]) == 0
    assert main(["plugin", "enable", data["plugin_id"], *options]) == 0
    capsys.readouterr()
    assert main(["skills", "roots", "--scope", scope, *options]) == 0
    paths = [r["path"] for r in json.loads(capsys.readouterr().out)["roots"]]
    for path in paths:
        assert main(["skills", "validate", path, "--scope", scope, *options]) == 1
        result = json.loads(capsys.readouterr().out)
        assert not result["skills"]
        (issue,) = result["diagnostics"]
        assert issue["code"] == "conflicting_package"
        assert all(p in issue["message"] for p in paths)


def _write_skill(root: Path, name: str, description: str, body: str = "Instructions.") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(
        f"""---
name: {name}
description: {description}
---
{body}
""",
        encoding="utf-8",
    )

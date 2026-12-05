from __future__ import annotations

import json
from pathlib import Path

import pytest

from ouro.cli.main import main


def test_skill_management_cli_lifecycle(tmp_path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "source" / "writer"
    _write_skill(source, "writer", "Write text.", "Version one.")
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "skills",
                "install",
                str(source),
                "--home",
                str(home),
                "--scope",
                "workspace",
                "--json",
            ]
        )
        == 0
    )
    installed = json.loads(capsys.readouterr().out)
    assert installed["action"] == "installed"
    assert installed["skills"][0]["scope"] == "workspace"

    assert main(["skills", "disable", "writer", "--home", str(home), "--json"]) == 0
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["action"] == "disabled"

    assert main(["skills", "show", "writer", "--home", str(home), "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["skill"]["enabled"] is False

    assert main(["skills", "list", "--all", "--home", str(home), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["skills"][0]["enabled"] is False
    assert listed["skills"][0]["managed"] is True

    assert main(["skills", "validate", "--home", str(home), "--json"]) == 0
    (configured_skill,) = json.loads(capsys.readouterr().out)["skills"]
    assert configured_skill["location"] == shown["skill"]["location"]
    assert configured_skill["enabled"] is False

    assert main(["skills", "enable", "writer", "--home", str(home), "--json"]) == 0
    capsys.readouterr()

    _write_skill(source, "writer", "Write text.", "Version two.")
    assert main(["skills", "update", "writer", "--home", str(home), "--json"]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["action"] == "updated"
    assert "Version two." in (workspace / ".ouro" / "skills" / "writer" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    assert main(["skills", "validate", str(source), "--home", str(home), "--json"]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["valid"] is True

    assert main(["skills", "remove", "writer", "--home", str(home), "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["action"] == "removed"
    assert not (workspace / ".ouro" / "skills" / "writer").exists()


def test_name_only_commands_choose_among_actionable_packages(tmp_path, capsys):
    home, collection = tmp_path / "home", tmp_path / "collection"
    for folder in ("one", "two"):
        _write_skill(collection / folder, "review", folder)

    def run(*args):
        assert main(["skills", *args, "--home", str(home), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    first = run("install", str(collection), "--skill", "one/SKILL.md")["skills"][0]["target"]
    second = run("install", str(collection), "--skill", "review")["skills"][0]["target"]
    one, two = (Path(target) / "SKILL.md" for target in (first, second))
    assert two.parent.name == "two"
    assert main(["skills", "disable", "review", "--home", str(home), "--json"]) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert str(one) in error and str(two) in error
    run("disable", str(one))
    assert run("disable", "review")["skills"][0]["target"] == second
    run("remove", str(two))
    _write_skill(two.parent, "review", "Manually installed")
    assert run("remove", "review")["skills"][0]["target"] == first
    assert two.is_file() and not one.exists()


def test_selected_document_can_be_read_and_toggled_with_unrelated_invalid_install(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"

    def run(command, location):
        assert main(["skills", command, location, "--home", str(home), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    source = tmp_path / "source" / "team"
    _write_skill(source, "review", "team")
    run("install", str(source))
    _write_skill(home / "skills" / "personal", "review", "personal")
    config = home / "config" / "config.json"
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["skills"]["installed"]["unrelated"] = {}
    raw["skills"]["paths"] = [{"path": str(home / "skills"), "source": "workspace"}]
    config.write_text(json.dumps(raw), encoding="utf-8")
    team = str(home / "skills" / "team" / "SKILL.md")
    personal = str(home / "skills" / "personal" / "SKILL.md")

    shown = run("show", team)["skill"]
    assert (shown["description"], shown["source"]) == ("team", "workspace")
    assert run("disable", team)["skills"][0]["scope"] == "workspace"
    assert run("show", team)["skill"]["enabled"] is False
    assert run("show", personal)["skill"]["enabled"] is True
    run("enable", team)
    assert run("show", team)["skill"]["enabled"] is True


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
    assert preview["skill_count"] == 1
    assert str(model_only / "SKILL.md") in preview["prompt"]
    assert str(user_only / "SKILL.md") not in preview["prompt"]
    (model_only / "SKILL.md").unlink()
    assert main(options) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "ok",
        "scope": "directories",
        "skill_count": 0,
        "prompt": "",
    }


def test_install_cli_requires_skill_selection_for_collections(tmp_path, capsys) -> None:
    source = tmp_path / "collection"
    _write_skill(source / "one", "one", "First.")
    _write_skill(source / "two", "two", "Second.")

    code = main(
        [
            "skills",
            "install",
            str(source),
            "--home",
            str(tmp_path / "home"),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 1
    assert payload["status"] == "failed"
    assert "use --skill NAME_OR_PATH or --all" in payload["error"]


def test_same_folder_in_two_scopes_can_be_selected_by_listed_location(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    options = ["--home", str(home), "--json"]
    for scope in ("workspace", "user"):
        source = tmp_path / "source" / scope / "review"
        _write_skill(source, "review", f"{scope} notes", f"{scope} instructions")
        assert main(["skills", "install", str(source), "--scope", scope, *options]) == 0
        capsys.readouterr()

    assert main(["skills", "list", *options]) == 0
    skills = json.loads(capsys.readouterr().out)["skills"]
    assert {item["source"] for item in skills} == {"workspace", "user"}
    assert main(["skills", "show", "review", *options]) == 1
    ambiguity = json.loads(capsys.readouterr().out)["error"]
    for skill in skills:
        assert skill["location"] in ambiguity
        assert skill["managed"] and skill["install"]["scope"] == skill["source"]
        assert main(["skills", "show", skill["location"], *options]) == 0
        shown = json.loads(capsys.readouterr().out)["skill"]
        assert shown["content"].strip().endswith(f"{skill['source']} instructions")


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

    expected = ["agents", "claude", "codex", "copilot"]
    expected.extend(["selected"] if isolated else ["original", "selected"])
    assert [(skill["name"], skill["source"]) for skill in listed["skills"]] == [
        (name, "user") for name in expected
    ]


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

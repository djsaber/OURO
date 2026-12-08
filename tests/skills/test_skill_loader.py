from __future__ import annotations

import json
import os
from io import StringIO
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from ouro.config.skills import SkillDiscoveryConfig
from ouro.core.errors import ConfigError
from ouro.prompts import render_agent_skills_prompt
from ouro.skills import (
    SkillDirectory,
    SkillLoader,
    SkillRoot,
    catalog_from_sources,
    default_skill_roots,
    load_skill_from_metadata,
)


def test_skill_details_prune_ignored_resource_directories(tmp_path, monkeypatch):
    root = tmp_path / "writer"
    _write_skill(root, "writer", "Write documents.")
    (root / "references").mkdir()
    (root / "references" / "style.txt").write_text("style", encoding="utf-8")
    for name in (".git", ".venv", "node_modules"):
        (root / name / "deep").mkdir(parents=True)
        (root / name / "deep" / "ignored.txt").write_text("ignored", encoding="utf-8")
    loader = SkillLoader(root.parent)
    (entry,) = loader.load_metadata()
    original_scandir = os.scandir

    def scandir(path):
        assert not any(part in {".git", ".venv", "node_modules"} for part in Path(path).parts)
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert load_skill_from_metadata(entry).resources == ["references/style.txt"]


def test_loader_uses_skill_md_as_the_manifest_and_loads_document_on_activation(tmp_path) -> None:
    skill_dir = tmp_path / "writer"
    _write_skill(
        skill_dir,
        "writer",
        "Draft and revise text. Use when the user asks for writing help.",
        body="# Writer\n\nFull skill instructions.",
        extra="""
license: Apache-2.0
compatibility: Requires a text editor
metadata:
  author: community
  version: "1.2"
allowed-tools: Read Write
user-invocable: false
argument-hint: "[topic]"
x-community-field: preserved
""",
    )
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "STYLE.md").write_text("Style guide", encoding="utf-8")

    loader = SkillLoader(tmp_path)
    metadata = loader.load_metadata()

    assert len(metadata) == 1
    assert metadata[0].name == "writer"
    assert metadata[0].identity.folder == skill_dir.name

    loaded = load_skill_from_metadata(metadata[0])
    assert loaded.content == (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert loaded.resources == ["references/STYLE.md"]


@pytest.mark.parametrize("content", ["Updated instructions without frontmatter.\n", ""])
def test_selected_skill_reads_current_document_without_content_checks(tmp_path, content):
    root = tmp_path / "writer"
    _write_skill(root, "writer", "Write documents.")
    metadata = SkillLoader(root.parent).load_metadata()[0]
    (root / "SKILL.md").write_text(content, encoding="utf-8")

    loaded = load_skill_from_metadata(metadata)

    assert loaded.content == content
    assert loaded.metadata == metadata


def test_catalog_stops_reading_after_frontmatter(tmp_path, monkeypatch):
    root = tmp_path / "writer"
    _write_skill(root, "writer", "Write documents.")
    open_file = Path.open
    skill_file = root / "SKILL.md"

    class MetadataStream(StringIO):
        def __next__(self):
            line = super().__next__()
            assert line != "BODY MUST NOT BE READ\n"
            return line

        def read(self, *args):
            raise AssertionError("catalog discovery must not read the complete document")

    def open_metadata(path, *args, **kwargs):
        if path == skill_file:
            return MetadataStream(
                "---\nname: writer\ndescription: Write documents.\n---\nBODY MUST NOT BE READ\n"
            )
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_metadata)
    assert SkillLoader(tmp_path).load_catalog().skills[0].name == "writer"


def test_loader_rejects_malformed_community_format_variants(tmp_path) -> None:
    skill_dir = tmp_path / "community-folder"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        """---
name: Community Skill
description: Use this skill when: the user asks for community help
allowed-tools:
  - Read
  - Bash
---

Community instructions.
""",
        encoding="utf-8",
    )

    catalog = SkillLoader(tmp_path).load_catalog()

    assert catalog.skills == []
    codes = {item.code for item in catalog.diagnostics}
    assert "invalid_yaml" in codes


def test_catalog_reads_its_fields_without_constructing_author_metadata(tmp_path):
    raw = (
        "---\ndefaults: &index\n  name: shared\n  description: Shared notes.\n"
        "  user-invocable: false\n<<: *index\nname: review\n"
        "author-metadata: {date: 2026-02-30, note: !community original}\n---\nUse this.\n"
    )
    document = tmp_path / "notes" / "SKILL.md"
    document.parent.mkdir()
    document.write_text(raw, encoding="utf-8")
    loader = SkillLoader(tmp_path)
    catalog = loader.load_catalog()
    assert not catalog.diagnostics
    (entry,) = catalog.skills
    assert (entry.name, entry.description) == ("review", "Shared notes.")
    assert load_skill_from_metadata(entry).content == raw


def test_loader_requires_name_and_description(tmp_path) -> None:
    _write_raw_skill(
        tmp_path / "missing-name",
        """---
description: Still discoverable.
---
Instructions.
""",
    )
    _write_raw_skill(
        tmp_path / "missing-description",
        """---
name: missing-description
---
Instructions.
""",
    )

    catalog = SkillLoader(tmp_path).load_catalog()

    assert catalog.skills == []
    assert {item.code for item in catalog.diagnostics} >= {
        "missing_name",
        "missing_description",
    }


def test_loader_only_discovers_direct_children_with_a_manifest(tmp_path) -> None:
    nested = tmp_path / "pack" / "nested-skill"
    _write_skill(nested, "nested-skill", "Use for nested tasks.")
    nonstandard = tmp_path / "nonstandard-manifest"
    nonstandard.mkdir()
    (nonstandard / "skill.json").write_text(
        json.dumps({"name": "nonstandard-manifest", "description": "Ignored format"}),
        encoding="utf-8",
    )
    ignored = tmp_path / "node_modules" / "ignored"
    _write_skill(ignored, "ignored", "Should not load.")

    catalog = SkillLoader(tmp_path).load_catalog()

    assert catalog.skills == []
    assert not catalog.diagnostics


def test_package_is_owned_by_its_direct_parent_root(tmp_path, monkeypatch):
    user_root = tmp_path / "user"
    workspace_root = tmp_path / "workspace"
    _write_skill(user_root / "review", "review", "User review instructions.")
    _write_skill(workspace_root / "review", "review", "Workspace review instructions.")
    reads = []
    open_file = Path.open

    def count_open(path, *args, **kwargs):
        if path.name == "SKILL.md":
            reads.append(path)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_open)

    catalog = catalog_from_sources(
        [
            SkillRoot(user_root, "user"),
            SkillRoot(user_root / "review", "workspace"),
            SkillRoot(workspace_root, "workspace"),
        ]
    )

    assert [(skill.source, skill.description) for skill in catalog.skills] == [
        ("user", "User review instructions."),
        ("workspace", "Workspace review instructions."),
    ]
    assert not catalog.diagnostics
    assert len(reads) == len(set(reads)) == 2


def test_only_the_selected_project_contributes_configured_workspace_paths(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    for workspace in (a, b):
        _write_skill(workspace / "team" / "review", "review", workspace.name)
    monkeypatch.chdir(a)
    policy = SkillDiscoveryConfig.model_validate(
        {
            "paths": [
                {"path": str(a / "team"), "source": "workspace"},
                {"path": "team", "source": "workspace"},
            ]
        }
    )

    def reviews(workspace):
        roots = default_skill_roots(home=tmp_path, cwd=workspace, config=policy)
        return [skill.description for skill in catalog_from_sources(roots).skills]

    assert reviews(b) == ["b"]
    assert reviews(None) == []


def test_central_config_controls_paths_and_disabled_skills(tmp_path, user_profile) -> None:
    home = tmp_path / "home"
    _write_skill(home / "skills" / "disabled-skill", "disabled-skill", "Disabled.")
    _write_skill(home / "shared-skills" / "shared", "shared", "Shared skill.")
    _write_skill(user_profile / "workspace" / "extra" / "local", "local", "Local skill.")
    config_dir = home / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "skills": {
                    "paths": ["shared-skills", {"path": "extra", "source": "workspace"}],
                    "disabled_packages": [{"scope": "ouro.user", "folder": "disabled-skill"}],
                    "disabled_domains": ["claude"],
                }
            }
        ),
        encoding="utf-8",
    )

    skills = SkillDirectory(home).inspect("~/workspace", include_disabled=False)[1].skills

    assert [(skill.name, skill.source) for skill in skills] == [
        ("local", "workspace"),
        ("shared", "user"),
    ]


def test_scoped_sources_distinguish_ouro_from_other_hosts(tmp_path, user_profile) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_skill(home / "skills" / "ouro-skill", "ouro-skill", "OURO guidance.")
    _write_skill(
        user_profile / ".codex" / "skills" / "codex-skill", "codex-skill", "Codex guidance."
    )
    _write_skill(
        workspace / ".codex" / "skills" / "workspace-skill",
        "workspace-skill",
        "Workspace Codex guidance.",
    )
    config_dir = home / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps(
            {"skills": {"disabled_domains": ["ouro"], "disabled_granularities": ["project"]}}
        ),
        encoding="utf-8",
    )

    catalog = SkillDirectory(home).inspect(workspace, include_disabled=False)[1]
    roots = default_skill_roots(home=home, cwd=workspace)

    assert [(skill.name, skill.origin, skill.source) for skill in catalog.skills] == [
        ("codex-skill", "codex", "user")
    ]
    states = {root.source_id: root.enabled for root in roots}
    assert states["ouro.user"] is False
    assert states["ouro.workspace"] is False
    assert states["codex.user"] is True
    assert states["codex.workspace"] is False


def test_configured_skill_paths_follow_ouro_domain(tmp_path) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_skill(home / "shared-skills" / "shared", "shared", "Shared guidance.")
    config_dir = home / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "skills": {
                    "paths": ["shared-skills"],
                    "disabled_domains": ["ouro"],
                }
            }
        ),
        encoding="utf-8",
    )

    assert SkillDirectory(home).inspect(workspace, include_disabled=False)[1].skills == []
    configured = next(
        root
        for root in default_skill_roots(home=home, cwd=workspace)
        if root.origin == "configured"
    )
    assert configured.enabled is False


@pytest.mark.parametrize("enabled", [False, True])
def test_duplicate_configured_root_cannot_reopen_a_native_root(tmp_path, enabled):
    _write_skill(tmp_path / "skills" / "review", "review", "Review changes.")
    config = SkillDiscoveryConfig.model_validate(
        {"paths": [{"path": "skills"}], "disabled_granularities": [] if enabled else ["global"]}
    )
    roots = default_skill_roots(
        home=tmp_path, cwd=tmp_path / "workspace", user_home=tmp_path / "profile", config=config
    )
    assert [(root.origin, root.enabled) for root in roots if root.path == tmp_path / "skills"] == [
        ("ouro", enabled)
    ]
    assert [item.origin for item in catalog_from_sources(roots).skills] == (
        ["ouro"] if enabled else []
    )


def test_removed_coarse_scan_fields_fail_with_migration_guidance(tmp_path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps({"skills": {"scan_codex": False}}),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="ouro-upgrade"):
        SkillDirectory(tmp_path).inspect(".", include_disabled=False)


def test_discovery_scans_cross_client_locations_and_renders_standard_catalog(
    tmp_path,
    user_profile,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "work & docs"
    workspace.mkdir()
    _write_skill(user_profile / ".agents" / "skills" / "pdf", "pdf", "Extract PDF text.")
    _write_skill(
        workspace / ".claude" / "skills" / "xlsx",
        'xlsx "tools"',
        "|-\n  Process <tables>\n  & spreadsheets.",
    )
    _write_skill(
        workspace / ".codex" / "skills" / "manual-only",
        "manual-only",
        "Only use when explicitly requested.",
        extra="disable-model-invocation: true",
    )

    catalog = SkillDirectory(home).inspect(workspace, include_disabled=False)[1]
    prompt = render_agent_skills_prompt(catalog.skills)

    lines = prompt.splitlines()
    entries = lines[lines.index("<available_skills>") + 1 : lines.index("</available_skills>")]
    assert all(line.startswith("<skill ") for line in entries)
    assert [
        (entry.attrib["name"], Path(entry.attrib["path"]), entry.text)
        for entry in map(ET.fromstring, entries)
    ] == [
        (
            "manual-only",
            workspace / ".codex/skills/manual-only/SKILL.md",
            "Only use when explicitly requested.",
        ),
        ("pdf", user_profile / ".agents/skills/pdf/SKILL.md", "Extract PDF text."),
        (
            'xlsx "tools"',
            workspace / ".claude/skills/xlsx/SKILL.md",
            "Process <tables> & spreadsheets.",
        ),
    ]


def test_domains_and_granularities_gate_exactly_their_packages(tmp_path):
    from itertools import product

    domains = ("agents", "ouro", "codex", "claude")
    levels = ("global", "project")
    home, profile, project = (tmp_path / name for name in ("home", "profile", "project"))
    for domain in domains:
        for level in levels:
            root = (profile if level == "global" else project) / f".{domain}"
            if domain == "ouro" and level == "global":
                root = home
            name = f"{domain}-{level}"
            _write_skill(root / "skills" / name, name, name)

    for states in product((False, True), repeat=6):
        switches = dict(zip((*domains, *levels), states, strict=True))
        config = SkillDiscoveryConfig.model_validate(
            {
                "disabled_domains": [d for d in domains if not switches[d]],
                "disabled_granularities": [g for g in levels if not switches[g]],
            }
        )
        roots = default_skill_roots(home=home, cwd=project, user_home=profile, config=config)
        assert {s.name for s in catalog_from_sources(roots).skills} == {
            f"{d}-{g}" for d in domains for g in levels if switches[d] and switches[g]
        }


def test_default_roots_include_native_and_community_conventions(tmp_path) -> None:
    home = tmp_path / "home"
    profile = tmp_path / "explicit-profile"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    roots = default_skill_roots(home=home, cwd=workspace, user_home=profile)
    paths = {root.path for root in roots}

    assert (home / "skills").resolve() in paths
    assert (profile / ".agents" / "skills").resolve() in paths
    assert (profile / ".claude" / "skills").resolve() in paths
    assert (profile / ".copilot" / "skills").resolve() not in paths
    assert (profile / ".codex" / "skills").resolve() in paths
    assert (workspace / ".agents" / "skills").resolve() in paths
    assert (workspace / ".claude" / "skills").resolve() in paths
    assert (workspace / ".github" / "skills").resolve() not in paths
    assert (workspace / ".codex" / "skills").resolve() in paths
    assert (workspace / ".ouro" / "skills").resolve() in paths
    assert {root.source_id for root in roots} == {
        "agents.user",
        "claude.user",
        "codex.user",
        "ouro.user",
        "agents.workspace",
        "claude.workspace",
        "codex.workspace",
        "ouro.workspace",
    }
    assert all(root.enabled for root in roots)


def test_ouro_home_env_preserves_other_hosts_user_roots(
    tmp_path, monkeypatch, user_profile
) -> None:
    home = tmp_path / "env-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("OURO_HOME", str(home))

    roots = default_skill_roots(cwd=workspace)

    assert (home / "skills").resolve() in {root.path for root in roots}
    user_roots = {root.origin: root.path for root in roots if root.source == "user"}
    assert user_roots == {
        "ouro": (home / "skills").resolve(),
        **{
            origin: (user_profile / f".{origin}" / "skills").resolve()
            for origin in ("agents", "claude", "codex")
        },
    }
    assert roots == default_skill_roots(home=home, cwd=workspace)


@pytest.mark.parametrize("enabled", [True, False])
def test_user_root_keeps_scope_when_home_is_inside_workspace(tmp_path, enabled) -> None:
    workspace = tmp_path / "workspace"
    home = workspace / ".ouro"
    _write_skill(home / "skills" / "review", "review", "Personal review.")
    config = SkillDiscoveryConfig(disabled_granularities=set() if enabled else {"global"})

    roots = default_skill_roots(home=home, cwd=workspace, config=config)
    catalog = catalog_from_sources(roots)

    root = next(root for root in roots if root.path == (home / "skills").resolve())
    assert root.source_id == "ouro.user"
    assert root.enabled is enabled
    assert [(skill.name, skill.source) for skill in catalog.skills] == (
        [("review", "user")] if enabled else []
    )


def test_identity_conflict_is_reported_and_repeated_declaration_is_read_once(tmp_path):
    from ouro.skills.loader import load_skill_catalog

    one, two = tmp_path / "one", tmp_path / "two"
    for root in (one, two):
        _write_skill(root / "review", "review", "Notes.")
    _write_skill(one / "other", "review", "Independent.")
    first = SkillLoader(one, scope="test.user")
    second = SkillLoader(two, scope="test.user")
    catalog = load_skill_catalog([first, second, first])
    assert [item.identity.folder for item in catalog.skills] == ["other"]
    (issue,) = catalog.diagnostics
    assert issue.code == "conflicting_package"
    assert all(str(root / "review" / "SKILL.md") in issue.message for root in (one, two))


def test_bad_direct_package_recovers_on_next_scan_without_enumerating_resources(tmp_path):
    _write_skill(tmp_path / "valid", "same", "Valid.")
    _write_skill(tmp_path / "broken", "same", "")
    _write_skill(tmp_path / "valid/examples/nested", "nested", "Resource only.")
    loader = SkillLoader(tmp_path)
    catalog = loader.load_catalog()
    assert [item.identity.folder for item in catalog.skills] == ["valid"]
    assert [(item.code, item.path) for item in catalog.diagnostics] == [
        ("missing_description", str(tmp_path / "broken/SKILL.md"))
    ]
    _write_skill(tmp_path / "broken", "same", "Repaired.")
    assert {item.identity.folder for item in loader.load_metadata()} == {"valid", "broken"}


def _write_skill(
    root,
    name: str,
    description: str,
    *,
    body: str = "Skill instructions.",
    extra: str = "",
) -> None:
    _write_raw_skill(
        root,
        f"""---
name: {name}
description: {description}
{extra.rstrip()}
---
{body}
""",
    )


def _write_raw_skill(root, content: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(content, encoding="utf-8")

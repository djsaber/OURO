from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ouro.cli.arguments import add_command_options
from ouro.cli.io import print_json
from ouro.kernel.errors import OuroError
from ouro.kernel.skill import SkillPackageId
from ouro.local import resolve_home

if TYPE_CHECKING:
    from ouro.config.views import SkillDiagnosticView
    from ouro.skills.management import SkillManagement


def _options(parser: argparse.ArgumentParser) -> None:
    add_command_options(parser)
    parser.add_argument(
        "--workspace",
        metavar="PATH",
        default=".",
        help="Workspace for skill discovery (default: current directory)",
    )
    parser.add_argument(
        "--scope", help="Source scope from skills roots; package commands default to ouro.user"
    )


def add_skills_parser(subparsers: argparse._SubParsersAction) -> None:
    skills_parser = subparsers.add_parser("skills", help="Manage Agent Skills")
    skills_subparsers = skills_parser.add_subparsers(dest="skills_command", required=True)

    skills_list_parser = skills_subparsers.add_parser(
        "list", help="List skills in the selected sources"
    )
    _options(skills_list_parser)
    listing = skills_list_parser.add_mutually_exclusive_group()
    listing.add_argument("--enabled-only", action="store_true", help="Show only available packages")
    listing.add_argument(
        "--all",
        dest="enabled_only",
        action="store_false",
        help="Show enabled and disabled packages (default)",
    )
    skills_list_parser.set_defaults(enabled_only=False)

    skills_show_parser = skills_subparsers.add_parser("show", help="Show a skill package")
    skills_show_parser.add_argument("skill_name", metavar="SKILL", help="Package folder name")
    _options(skills_show_parser)

    skills_roots_parser = skills_subparsers.add_parser("roots", help="Show skill search roots")
    _options(skills_roots_parser)

    skills_prompt_parser = skills_subparsers.add_parser(
        "prompt",
        help="Preview the model-visible skills from directories or an explicit plugin scope",
    )
    _options(skills_prompt_parser)

    skills_validate_parser = skills_subparsers.add_parser(
        "validate",
        help="Report directory discovery results and loading errors",
    )
    skills_validate_parser.add_argument("path", nargs="?", help="SKILL.md or directory")
    _options(skills_validate_parser)

    for command, help_text in (
        ("enable", "Enable a discovered skill"),
        ("disable", "Disable a discovered skill"),
    ):
        command_parser = skills_subparsers.add_parser(command, help=help_text)
        command_parser.add_argument("skill_name", metavar="SKILL", help="Package folder name")
        _options(command_parser)


def _with_skill_management[T](
    home: str | Path | None,
    workspace: str | Path,
    scope: str | None,
    operation: Callable[[SkillManagement], T],
) -> T:
    from ouro.server.client import EngineClient
    from ouro.skills.context import SkillDirectory
    from ouro.skills.management import SkillManagement

    cwd = Path(workspace).expanduser().resolve()
    directory = SkillDirectory(resolve_home(home))
    if scope is not None and scope.startswith("plugin:"):

        async def packages():
            async with await EngineClient.connect(directory.home) as client:
                return await client.declared_skills()

        directory = directory.with_declarations(asyncio.run(packages()))
    return operation(SkillManagement(directory, cwd))


def run_skill_command(args: argparse.Namespace) -> int:
    scope = args.scope

    def query[T](operation: Callable[[SkillManagement], T]) -> T:
        return _with_skill_management(args.home, args.workspace, scope, operation)

    try:
        if args.skills_command == "list":
            catalog = query(
                lambda m: m.catalog(scope=scope, include_disabled=not args.enabled_only)
            )
            if args.json:
                print_json(
                    {
                        "status": "ok",
                        "scope": scope or "directories",
                        **catalog.model_dump(mode="json"),
                    }
                )
            else:
                if not catalog.skills:
                    print("No skills found.")
                for skill in catalog.skills:
                    state = "enabled" if skill.enabled else "disabled"
                    print(
                        f"- [{skill.identity.scope}] {skill.identity.folder} ({state}) "
                        f"{skill.name} — {skill.location}"
                    )
                _print_diagnostics(catalog.diagnostics)
            return 0
        if args.skills_command == "roots":
            roots = query(lambda m: m.roots(scope))
            if args.json:
                print_json(
                    {"status": "ok", "roots": [root.model_dump(mode="json") for root in roots]}
                )
            else:
                for root in roots:
                    state = "enabled" if root.enabled else "disabled"
                    exists = "exists" if root.exists else "missing"
                    print(f"- {root.scope}: {root.path} ({state}, {exists})")
            return 0
        if args.skills_command == "validate":
            result = query(lambda m: m.validate(args.path, scope=scope))
            if args.json:
                print_json(
                    {"status": "ok" if result.valid else "failed", **result.model_dump(mode="json")}
                )
            else:
                print(f"Discovered {len(result.skills)} skill(s).")
                _print_diagnostics(result.diagnostics)
            return 0 if result.valid else 1
        if args.skills_command == "prompt":
            preview = query(lambda m: m.prompt(scope))
            if args.json:
                print_json(
                    {
                        "status": "ok",
                        "scope": scope or "directories",
                        **preview.model_dump(mode="json"),
                    }
                )
            else:
                print(preview.prompt or "No skills are visible to the model.")
            return 0

        identity = SkillPackageId(scope=scope or "ouro.user", folder=args.skill_name)
        if args.skills_command == "show":
            loaded = query(lambda m: m.show(identity))
            skill = loaded.skill
            if args.json:
                print_json(
                    {
                        "status": "ok",
                        "skill": {
                            **skill.model_dump(mode="json"),
                            "content": loaded.content,
                            "resources": loaded.resources,
                        },
                    }
                )
            else:
                print(
                    f"Skill: {skill.name}\nPackage: {identity.folder}\nSource: {identity.scope}\n"
                    f"Enabled: {'yes' if skill.enabled else 'no'}\nLocation: {skill.location}\n"
                    f"Description: {skill.description}"
                )
                if loaded.resources:
                    print(f"Resources: {', '.join(loaded.resources)}")
                print(f"\n{loaded.content}")
            return 0
        enabled = args.skills_command == "enable"
        toggle = query(lambda m: m.set_enabled(identity, enabled=enabled))
        skill = toggle.skill
        if args.json:
            print_json(
                {
                    "status": "ok",
                    "action": toggle.change.action,
                    "skills": [
                        {
                            **skill.model_dump(mode="json"),
                            "scope": identity.scope,
                            "target": str(Path(skill.location).parent),
                        }
                    ],
                    "diagnostics": [],
                }
            )
        else:
            print(
                f"Skill {toggle.change.action}: {identity.scope}/{identity.folder} "
                f"-> {skill.location}"
            )
        return 0
    except (OuroError, OSError, ValueError) as exc:
        if args.json:
            print_json({"status": "failed", "error": str(exc)})
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


def _print_diagnostics(diagnostics: Sequence[SkillDiagnosticView]) -> None:
    for item in diagnostics:
        print(f"{item.level.title()}: [{item.scope}] {item.message} ({item.path})", file=sys.stderr)

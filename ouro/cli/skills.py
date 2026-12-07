from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence
from contextlib import redirect_stdout
from pathlib import Path

from ouro.application.configuration.skills import SkillManagement
from ouro.application.contracts.configuration import SkillDiagnosticView
from ouro.cli.output import print_json
from ouro.core.callbacks import run_blocking
from ouro.core.errors import OuroError
from ouro.core.input_content import SkillPackageId
from ouro.local_configuration import build_local_configuration


def _with_skill_management[T](
    home: str | Path | None,
    workspace: str | Path,
    scope: str | None,
    operation: Callable[[SkillManagement], T],
) -> T:
    cwd = Path(workspace).expanduser().resolve()
    if scope is None or not scope.startswith("plugin:"):
        return operation(build_local_configuration(home, workspace=cwd).skills)

    from ouro.local_application import open_local_plugin_skills

    async def query() -> T:
        async with open_local_plugin_skills(home, cwd) as management:
            return await run_blocking(operation, management)

    # Keep plugin startup output separate from the command result (including JSON).
    with redirect_stdout(sys.stderr):
        return asyncio.run(query())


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

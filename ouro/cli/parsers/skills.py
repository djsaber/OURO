"""Register skills command arguments."""

from __future__ import annotations

import argparse

from ouro.cli.parsers.arguments import add_command_options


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

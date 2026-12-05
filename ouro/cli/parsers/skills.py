"""Register skills command arguments."""

from __future__ import annotations

import argparse

from ouro.cli.parsers.arguments import add_command_options


def add_skills_parser(subparsers: argparse._SubParsersAction) -> None:
    skills_parser = subparsers.add_parser("skills", help="Manage Agent Skills")
    skills_subparsers = skills_parser.add_subparsers(dest="skills_command", required=True)

    skills_list_parser = skills_subparsers.add_parser("list", help="List local directory skills")
    add_command_options(skills_list_parser)
    skills_list_parser.add_argument(
        "--all",
        dest="skills_all",
        action="store_true",
        help="Include disabled skills",
    )

    skills_show_parser = skills_subparsers.add_parser("show", help="Show a local directory skill")
    skills_show_parser.add_argument(
        "skill_name", metavar="SKILL", help="Name or listed SKILL.md path"
    )
    add_command_options(skills_show_parser)

    skills_roots_parser = skills_subparsers.add_parser("roots", help="Show skill search roots")
    add_command_options(skills_roots_parser)

    skills_prompt_parser = skills_subparsers.add_parser(
        "prompt",
        help="Preview directory skills in the prompt. The running Host adds plugin skills.",
    )
    add_command_options(skills_prompt_parser)

    skills_validate_parser = skills_subparsers.add_parser(
        "validate",
        help="Report directory discovery results and loading errors",
    )
    skills_validate_parser.add_argument("path", nargs="?", help="SKILL.md or directory")
    add_command_options(skills_validate_parser)

    skills_install_parser = skills_subparsers.add_parser(
        "install",
        help="Install skills from a local directory or git URL",
    )
    skills_install_parser.add_argument("source", help="Local path, git URL, or github:owner/repo")
    skills_install_parser.add_argument("--home", metavar="HOME", help="Override OURO_HOME")
    skills_install_parser.add_argument(
        "--scope",
        choices=["user", "workspace"],
        default="user",
        help="Install into OURO_HOME/skills or ./.ouro/skills",
    )
    install_selection = skills_install_parser.add_mutually_exclusive_group()
    install_selection.add_argument(
        "--skill", dest="skill_selector", help="Name or path to SKILL.md within the source"
    )
    install_selection.add_argument(
        "--all",
        dest="install_all",
        action="store_true",
        help="Install every discoverable package in the source",
    )
    skills_install_parser.add_argument("--ref", help="Git branch or tag")
    skills_install_parser.add_argument(
        "--force",
        action="store_true",
        help="Replace the existing target directory",
    )
    skills_install_parser.add_argument("--json", action="store_true", help="Print JSON")

    skills_update_parser = skills_subparsers.add_parser(
        "update",
        help="Update an Ouro-managed skill from its recorded source",
    )
    skills_update_parser.add_argument(
        "skill_name", metavar="SKILL", help="Name or listed SKILL.md path"
    )
    add_command_options(skills_update_parser)

    skills_remove_parser = skills_subparsers.add_parser(
        "remove",
        help="Remove an Ouro-managed skill",
    )
    skills_remove_parser.add_argument(
        "skill_name", metavar="SKILL", help="Package name or native SKILL.md path"
    )
    skills_remove_parser.add_argument("--home", metavar="HOME", help="Override OURO_HOME")
    skills_remove_parser.add_argument(
        "--force",
        action="store_true",
        help="Remove an unregistered skill from an Ouro-native skill directory",
    )
    skills_remove_parser.add_argument("--json", action="store_true", help="Print JSON")

    for command, help_text in (
        ("enable", "Enable a discovered skill"),
        ("disable", "Disable a discovered skill"),
    ):
        command_parser = skills_subparsers.add_parser(command, help=help_text)
        command_parser.add_argument(
            "skill_name", metavar="SKILL", help="Name or listed SKILL.md path"
        )
        add_command_options(command_parser)

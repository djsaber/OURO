"""Build the CLI parser with explicit command registration order."""

from __future__ import annotations

import argparse
from typing import Any

from ouro import __version__
from ouro.cli.commands.agents import add_agent_parser
from ouro.cli.commands.approvals import add_approval_parsers
from ouro.cli.commands.config import add_config_parser
from ouro.cli.commands.data import add_data_parser
from ouro.cli.commands.mcp import add_mcp_parser
from ouro.cli.commands.plugins import add_plugin_parser
from ouro.cli.commands.provider_parser import add_provider_parser
from ouro.cli.commands.resources import add_resource_parser
from ouro.cli.commands.run import add_run_parser
from ouro.cli.commands.sessions import add_session_parser
from ouro.cli.commands.skills import add_skills_parser
from ouro.cli.commands.usage import add_usage_parser
from ouro.kernel.permissions import SESSION_APPROVAL_MODES


class OuroArgumentParser(argparse.ArgumentParser):
    """Render command examples predictably while retaining wrapped option help."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = OuroArgumentParser(
        prog="ouro",
        description=(
            "Local-first agent runtime for interactive work, one-shot runs, and durable "
            "Session management.\nRun without a command to start the full-screen TUI."
        ),
        epilog="""Getting started:
  ouro
  ouro provider templates
  ouro provider add openai --type openai --api-key-env OPENAI_API_KEY --default
  ouro run "Explain this repository"

Use 'ouro COMMAND --help' to inspect a workflow and its examples.""",
    )
    parser.add_argument("--home", metavar="HOME", help="Override OURO_HOME for the TUI")

    parser.add_argument("--system-prompt", help="Override the default system prompt")
    parser.add_argument(
        "--session",
        dest="resume_session_id",
        help="Resume a saved session with its own approval and unattended settings",
    )
    parser.add_argument(
        "--approval-mode",
        dest="tui_approval_mode",
        choices=SESSION_APPROVAL_MODES,
        default=None,
        help="Initial approval mode for a new TUI Session",
    )
    parser.add_argument(
        "--unattended",
        dest="tui_unattended",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Set unattended operation for new sessions without changing approval mode",
    )
    parser.add_argument(
        "--afk",
        dest="tui_afk",
        action="store_true",
        help="AFK preset for new sessions (--approval-mode full_auto --unattended)",
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show version and exit",
    )
    subparsers = parser.add_subparsers(dest="command")

    add_run_parser(subparsers)
    add_agent_parser(subparsers)
    add_session_parser(subparsers)
    add_resource_parser(subparsers)
    add_approval_parsers(subparsers)
    add_config_parser(subparsers)
    add_provider_parser(subparsers)
    add_mcp_parser(subparsers)
    add_plugin_parser(subparsers)
    add_skills_parser(subparsers)
    add_usage_parser(subparsers)
    add_data_parser(subparsers)

    return parser

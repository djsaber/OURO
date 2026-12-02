"""Register approvals command arguments."""

from __future__ import annotations

import argparse

from ouro.cli.parsers.arguments import add_command_options, parse_json_object


def add_approval_parsers(subparsers: argparse._SubParsersAction) -> None:
    approve_parser = subparsers.add_parser(
        "approve",
        help="Approve a pending tool call for a session",
    )
    approve_parser.add_argument("session_id", help="Session id")
    approve_parser.add_argument("--run", dest="run_id", help="Run id (default: active run)")
    approve_parser.add_argument(
        "--modify",
        type=parse_json_object,
        help="Modified tool arguments as a JSON object",
    )
    add_command_options(approve_parser, session_backend=True)

    reject_parser = subparsers.add_parser(
        "reject",
        help="Reject a pending tool call for a session",
    )
    reject_parser.add_argument("session_id", help="Session id")
    reject_parser.add_argument("--run", dest="run_id", help="Run id (default: active run)")
    reject_parser.add_argument("--reason", default="User rejected", help="Rejection reason")
    add_command_options(reject_parser, session_backend=True)

    abort_parser = subparsers.add_parser(
        "abort",
        help="Abort the active run for a session",
    )
    abort_parser.add_argument("session_id", help="Session id")
    abort_parser.add_argument("--run", dest="run_id", help="Run id (default: active run)")
    abort_parser.add_argument("--reason", default="User aborted", help="Abort reason")
    add_command_options(abort_parser, session_backend=True)

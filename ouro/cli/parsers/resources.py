"""Register resources command arguments."""

from __future__ import annotations

import argparse

from ouro.cli.parsers.arguments import _add_command_options


def _add_resource_parser(subparsers: argparse._SubParsersAction) -> None:
    resource_parser = subparsers.add_parser("resource", help="Manage Session resources")
    resource_subparsers = resource_parser.add_subparsers(
        dest="resource_command",
        required=True,
    )

    import_parser = resource_subparsers.add_parser("import", help="Import a local file")
    import_parser.add_argument("session_id", help="Session id")
    import_parser.add_argument("path", help="Source file")
    import_parser.add_argument("--media-type", help="Override detected media type")
    _add_command_options(import_parser, session_backend=True)

    list_parser = resource_subparsers.add_parser("list", help="List Session resources")
    list_parser.add_argument("session_id", help="Session id")
    _add_command_options(list_parser, session_backend=True)

    show_parser = resource_subparsers.add_parser("show", help="Show resource metadata")
    show_parser.add_argument("session_id", help="Session id")
    show_parser.add_argument("resource_id", help="Resource id")
    _add_command_options(show_parser, session_backend=True)

    export_parser = resource_subparsers.add_parser("export", help="Export resource content")
    export_parser.add_argument("session_id", help="Session id")
    export_parser.add_argument("resource_id", help="Resource id")
    export_parser.add_argument("output", help="Destination file")
    export_parser.add_argument("--force", action="store_true", help="Replace destination")
    _add_command_options(export_parser, session_backend=True)

    remove_parser = resource_subparsers.add_parser("remove", help="Remove a Session reference")
    remove_parser.add_argument("session_id", help="Session id")
    remove_parser.add_argument("resource_id", help="Resource id")
    remove_parser.add_argument("--force", action="store_true", help="Skip confirmation")
    _add_command_options(remove_parser, session_backend=True)

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        return 130


def _main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["_engine"]:
        from ouro.server.__main__ import main as serve

        return serve(arguments[1:])
    from ouro.tui.terminal.startup import TerminalStartup

    with TerminalStartup(enabled=not arguments) as startup:
        from ouro.cli.io import report_error
        from ouro.kernel.errors import (
            ConflictError,
            InvalidBundleError,
            MissingRecordError,
            OuroError,
        )

        args = None
        try:
            if not arguments:
                from ouro.tui.entry import run_tui

                return run_tui(startup=startup)
            from ouro.cli.parser import build_parser

            args = build_parser().parse_args(arguments)
            _validate_host_options(args)
            if args.command is None:
                from ouro.tui.entry import run_tui

                startup.start()
                return run_tui(
                    home=args.home,
                    system_prompt=args.system_prompt,
                    approval_mode="auto" if args.tui_afk else args.tui_approval_mode,
                    interaction_mode="unattended" if args.tui_afk else "interactive",
                    resume_session_id=args.resume_session_id,
                    startup=startup,
                )
            from ouro.cli.dispatch import dispatch

            return dispatch(args)
        except (OuroError, ConflictError, InvalidBundleError, MissingRecordError, OSError) as exc:
            startup.close()
            return report_error(
                exc,
                json_mode=getattr(args, "json", False),
            )


def _validate_host_options(args: argparse.Namespace) -> None:
    from ouro.kernel.errors import ConfigError

    if args.command is not None and (
        args.resume_session_id is not None or args.tui_afk or args.tui_approval_mode != "inherit"
    ):
        raise ConfigError(
            "--session, --approval-mode, and --afk before a command are TUI options; "
            "use 'ouro COMMAND --help' for command-specific options"
        )


if __name__ == "__main__":
    raise SystemExit(main())

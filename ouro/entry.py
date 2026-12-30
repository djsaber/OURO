"""Compose the interactive host only when a terminal is requested."""

from argparse import Namespace


def launch_terminal(args: Namespace | None) -> int:
    from ouro.tui.terminal.startup import TerminalStartup

    with TerminalStartup(enabled=True) as startup:
        from ouro.tui.entry import run_tui

        if args is None:
            return run_tui(startup=startup)
        return run_tui(
            home=args.home,
            system_prompt=args.system_prompt,
            approval_mode="full_auto" if args.tui_afk else (args.tui_approval_mode or "ask"),
            unattended=True if args.tui_afk else bool(args.tui_unattended),
            resume_session_id=args.resume_session_id,
            startup=startup,
        )

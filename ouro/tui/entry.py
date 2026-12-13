from contextlib import nullcontext
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from ouro.kernel.session import ApprovalMode as SessionApprovalMode
    from ouro.kernel.session import InteractionMode
    from ouro.tui.terminal.startup import TerminalStartup
    from ouro.tui.terminal.theme import TuiTheme
    from ouro.tui.workspace.welcome.model import ThemePackage


def run_tui(
    *,
    home: str | Path | None = None,
    system_prompt: str | None = None,
    approval_mode: SessionApprovalMode = "inherit",
    interaction_mode: InteractionMode = "interactive",
    resume_session_id: str | None = None,
    theme: TuiTheme | None = None,
    welcome_packages: tuple[ThemePackage, ...] = (),
    startup: TerminalStartup | None = None,
) -> int:
    """Run the full-screen Textual Host and return its process exit code."""

    from ouro.tui.terminal.startup import TerminalStartup

    with nullcontext(startup) if startup is not None else TerminalStartup() as feedback:
        from ouro.tui.app import OuroTuiApp

        result = OuroTuiApp(
            home=home,
            system_prompt=system_prompt,
            approval_mode=approval_mode,
            interaction_mode=interaction_mode,
            resume_session_id=resume_session_id,
            theme=theme,
            welcome_packages=welcome_packages,
            startup=feedback,
        ).run()
        return result if isinstance(result, int) else 0

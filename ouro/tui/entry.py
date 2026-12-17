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

    import asyncio

    from ouro.tui.terminal.startup import TerminalStartup

    async def run(feedback: TerminalStartup) -> int:
        from ouro.local import resolve_home
        from ouro.server.client import EngineClient

        root = resolve_home(home)
        # On a cold start, launch the engine before importing Textual. The window
        # still awaits the connection in its cancellable startup worker.
        connection = asyncio.create_task(EngineClient.connect(root), eager_start=True)
        try:
            from ouro.tui.app import OuroTuiApp

            app = OuroTuiApp(
                home=root,
                system_prompt=system_prompt,
                approval_mode=approval_mode,
                interaction_mode=interaction_mode,
                resume_session_id=resume_session_id,
                theme=theme,
                welcome_packages=welcome_packages,
                client=connection,
                startup=feedback,
            )
            result = await app.run_async()
            return result if isinstance(result, int) else 0
        finally:
            connection.cancel()
            await asyncio.gather(connection, return_exceptions=True)

    with nullcontext(startup) if startup is not None else TerminalStartup() as feedback:
        return asyncio.run(run(feedback))

"""Compose the optional official distribution with the welcome framework.

Only this application boundary knows the installed distribution's name. Framework
contracts and preference storage remain usable without extension code or NumPy.
"""

from importlib import import_module
from typing import cast

from ouro.tui.workspace.welcome import ThemePackage

INSTALL_HINT = "Install ouro-agent[themes] in the OURO environment and restart the TUI."


def load_theme_packages() -> tuple[tuple[ThemePackage, ...], str | None]:
    """Load lightweight metadata for the optional theme extension, once per App."""
    try:
        package = import_module("ouro_tui_themes.packs")
        packages = package.PACKAGES
    except ModuleNotFoundError as exc:
        if exc.name in {"ouro_tui_themes", "ouro_tui_themes.packs"}:
            return (), f"ouro-tui-themes is not installed. {INSTALL_HINT}"
        if exc.name and exc.name.startswith("ouro."):
            return (), f"ouro-tui-themes is incompatible ({exc}). {INSTALL_HINT}"
        raise
    except (ImportError, AttributeError) as exc:
        return (), f"ouro-tui-themes could not load: {exc}. {INSTALL_HINT}"
    return cast(tuple[ThemePackage, ...], packages), None

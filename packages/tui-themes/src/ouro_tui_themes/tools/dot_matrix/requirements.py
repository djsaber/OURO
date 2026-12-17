"""Availability of the optional numerical backend; no renderer imports."""

from importlib import import_module

_INSTALL_HINT = "Install ouro-agent[themes] in the OURO environment and restart the TUI."


def check_requirements() -> str | None:
    """Check that NumPy can be imported."""
    try:
        import_module("numpy")
    except (ImportError, OSError) as exc:
        return f"numpy could not load: {exc}. {_INSTALL_HINT}"
    return None

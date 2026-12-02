from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from ouro.sdk.plugins.run_drivers import RunDriverContext


@dataclass
class PluginInvocation:
    owner_id: str
    writable: bool
    session_id: str | None = None
    run_id: str | None = None
    workspace: str | None = None
    active: bool = True
    native_run: RunDriverContext | None = None
    parent: PluginInvocation | None = None

    def require_active(self) -> None:
        if not self.active:
            raise RuntimeError("plugin invocation has finished")
        if self.parent is not None:
            self.parent.require_active()

    def close(self) -> None:
        self.active = False


current_invocation: ContextVar[PluginInvocation | None] = ContextVar(
    "ouro_plugin_invocation", default=None
)


@contextmanager
def plugin_invocation(
    owner_id: str,
    *,
    writable: bool,
    session_id: str | None = None,
    run_id: str | None = None,
    workspace: str | None = None,
    native_run: RunDriverContext | None = None,
    inherit_run_ports: bool = True,
) -> Generator[PluginInvocation]:
    parent = current_invocation.get() if native_run is None else None
    if parent is not None:
        parent.require_active()
        writable = writable and parent.writable
        session_id = parent.session_id
        run_id = parent.run_id
        workspace = parent.workspace
        native_run = parent.native_run if inherit_run_ports else None
    invocation = PluginInvocation(
        owner_id, writable, session_id, run_id, workspace, native_run=native_run, parent=parent
    )
    token = current_invocation.set(invocation)
    try:
        yield invocation
    finally:
        invocation.close()
        current_invocation.reset(token)

from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from textual.screen import Screen
from textual.worker import Worker

from ouro.tui.terminal.theme import TuiTheme

if TYPE_CHECKING:
    from ouro.tui.runtime.client import HostClient


class ChooseScreen(Protocol):
    def __call__[T](self, screen: Screen[T]) -> Awaitable[T]: ...


class Notify(Protocol):
    def __call__(
        self,
        message: str,
        *,
        title: str = "",
        severity: Literal["information", "warning", "error"] = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None: ...


class RunWorker(Protocol):
    def __call__[T](
        self,
        work: Callable[[], Coroutine[None, None, T]],
        *,
        group: str,
        name: str = "",
        exclusive: bool = False,
    ) -> Worker[T]: ...


@dataclass(frozen=True, slots=True)
class WorkflowContext:
    """Window operations available to interactive workflows."""

    client: HostClient
    theme: Callable[[], TuiTheme]
    show: Callable[[Screen], object]
    choose: ChooseScreen
    notify: Notify
    loading: Callable[[str | None], AbstractContextManager[None]]
    start: RunWorker

    def notify_error(
        self,
        error: Exception | str,
        *,
        title: str = "",
        severity: Literal["error", "warning"] = "error",
    ) -> None:
        self.notify(str(error), title=title, severity=severity, markup=False)

    @contextmanager
    def reporting(self, title: str) -> Iterator[None]:
        """Report an operation failure in the current window and keep its menu open."""
        try:
            yield
        except Exception as exc:
            self.notify_error(exc, title=title)

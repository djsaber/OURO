from __future__ import annotations

import pytest

from ouro.cli.commands.run import _run_exit_code
from ouro.cli.io import error_exit_code
from ouro.kernel.errors import PersistenceError


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("completed", 0),
        ("waiting_approval", 4),
        ("waiting_user", 4),
        ("aborted", 5),
        ("paused", 4),
        ("failed", 1),
    ],
)
def test_run_exit_codes(status: str, expected: int) -> None:
    assert _run_exit_code(status, None) == expected


def test_failed_run_with_tool_error_uses_tool_exit_code() -> None:
    assert _run_exit_code("failed", "tool_execution_failed") == 6


def test_persistence_error_uses_persistence_exit_code() -> None:
    assert error_exit_code(PersistenceError("disk full")) == 7

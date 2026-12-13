"""Format CLI results, diagnostics and exit codes."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import datetime
from functools import wraps
from typing import Any

from ouro.kernel.errors import ConfigError, CredentialError, OuroError, PersistenceError


def json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Unsupported output type: {type(value).__name__}")


def print_json(value: object, *, indent: int | None = None) -> None:
    print(json.dumps(value, default=json_value, ensure_ascii=False, indent=indent))


def error_exit_code(exc: Exception) -> int:
    if isinstance(exc, CredentialError):
        return 3
    if isinstance(exc, ConfigError):
        return 2
    if isinstance(exc, PersistenceError):
        return 7
    return 1


def report_error(exc: Exception, *, json_mode: bool) -> int:
    if json_mode:
        payload = {"status": "failed", "error": str(exc), "error_type": type(exc).__name__}
        print_json(payload)
    else:
        print(f"Error: {exc}", file=sys.stderr)
    return error_exit_code(exc)


def reports_ouro_errors[**P](command: Callable[P, int]) -> Callable[P, int]:
    """Render application failures using the command's keyword-only JSON option."""

    @wraps(command)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> int:
        try:
            return command(*args, **kwargs)
        except OuroError as exc:
            return report_error(exc, json_mode=bool(kwargs.get("json_mode", False)))

    return wrapped

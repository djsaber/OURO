"""Format CLI results, diagnostics and exit codes."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

from ouro.kernel.errors import ConfigError, CredentialError, PersistenceError


def json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Unsupported output type: {type(value).__name__}")


def print_json(value: object, *, indent: int | None = None) -> None:
    print(json.dumps(value, default=json_value, ensure_ascii=False, indent=indent))


def error_exit_code(exc: Exception) -> int:
    if getattr(exc, "code", None) == "authorization_cancelled":
        return 5
    if isinstance(exc, CredentialError):
        return 3
    if isinstance(exc, ConfigError):
        return 2
    if isinstance(exc, PersistenceError):
        return 7
    return 1


def report_error(exc: Exception, *, json_mode: bool) -> int:
    if json_mode:
        payload: dict[str, object] = {
            "status": "failed",
            "error": str(exc),
            "error_type": type(exc).__name__,
        }
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code:
            payload["error_code"] = code
        print_json(payload)
    else:
        print(f"Error: {exc}", file=sys.stderr)
    return error_exit_code(exc)

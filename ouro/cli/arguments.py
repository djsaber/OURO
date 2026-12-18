"""Shared CLI workspace and output argument helpers."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable


def add_home_option(parser: argparse.ArgumentParser) -> None:
    """An omitted subcommand option must leave the root parser's home intact."""
    parser.add_argument(
        "--home", metavar="HOME", default=argparse.SUPPRESS, help="Override OURO_HOME"
    )


def add_command_options(parser: argparse.ArgumentParser) -> None:
    """Register the common home and JSON options in their CLI help order."""
    add_home_option(parser)
    parser.add_argument("--json", action="store_true", help="Print JSON")


def canonical_choice(values: dict[str, str]) -> Callable[[str], str]:
    def parse(value: str) -> str:
        try:
            return values[value]
        except KeyError as exc:
            choices = ", ".join(values)
            raise argparse.ArgumentTypeError(f"choose one of: {choices}") from exc

    return parse


def parse_json_object(value: str) -> dict[str, object]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("value must be a JSON object")
    return parsed


def parse_output_limit(value: str, *, empty: str = "none") -> int | None:
    if value.casefold() == empty:
        return None
    try:
        limit = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a positive integer or {empty}") from None
    if limit < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer or {empty}")
    return limit

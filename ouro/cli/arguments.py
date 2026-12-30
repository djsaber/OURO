"""Shared CLI workspace and output argument helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from ouro.kernel.errors import ConfigError
from ouro.kernel.reasoning import ReasoningRequest

if TYPE_CHECKING:
    from ouro.config.provider_models import ProviderRuntimeOptions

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


class _OutputOptions(TypedDict):
    home: str | None
    json_mode: bool


def output_options(args: argparse.Namespace) -> _OutputOptions:
    return {"home": args.home, "json_mode": args.json}


def runtime_options(args: argparse.Namespace) -> ProviderRuntimeOptions:
    from ouro.cli.commands.provider_parser import ENDPOINT_CAPABILITY_FLAGS
    from ouro.config.provider_models import ProviderRuntimeOptions

    fields = (
        "provider_id",
        "endpoint_id",
        "base_url",
        "api_path",
        "api_key",
        "api_key_env",
        "timeout",
        "temperature",
        "context_window",
        *ENDPOINT_CAPABILITY_FLAGS,
    )
    values = {name: value for name in fields if (value := getattr(args, name)) is not None}
    if hasattr(args, "max_output_tokens"):
        values["max_output_tokens"] = args.max_output_tokens
    reasoning = reasoning_request(args)
    if reasoning is not None:
        values["reasoning_request"] = reasoning
    return ProviderRuntimeOptions.model_validate(values)


def reasoning_request(args: argparse.Namespace) -> ReasoningRequest | None:
    mode = args.thinking_mode
    effort = args.thinking_effort
    if mode is None and effort is None:
        return None
    try:
        return ReasoningRequest(mode=mode or "default", effort=effort)
    except ValueError as exc:
        raise ConfigError(f"invalid reasoning request: {exc}") from exc

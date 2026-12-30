from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable


def _agent_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.agents import run_agent_command

    return asyncio.run(run_agent_command(args))


def _plugin_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.plugins import run_plugin_command

    return run_plugin_command(args)


def _skill_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.skills import run_skill_command

    return run_skill_command(args)


def _data_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.data import run_data_command

    return run_data_command(args)


def dispatch(args: argparse.Namespace) -> int:
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "run": _run_command,
        "agent": _agent_command,
        "session": _session_command,
        "resource": _resource_command,
        "approve": _approval_command,
        "reject": _approval_command,
        "abort": _approval_command,
        "config": _config_command,
        "provider": _provider_command,
        "mcp": _mcp_command,
        "plugin": _plugin_command,
        "skills": _skill_command,
        "usage": _usage_command,
        "data": _data_command,
    }
    handler = handlers.get(args.command)
    if handler is None:
        raise AssertionError(f"unknown command: {args.command}")
    return handler(args)


def _run_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.run import run_run_command

    return run_run_command(args)


def _session_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.sessions import run_session_command

    return run_session_command(args)


def _approval_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.approvals import run_approval_command

    return run_approval_command(args)


def _resource_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.resources import run_resource_command

    return run_resource_command(args)


def _config_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.config import run_config_command

    return run_config_command(args)


def _provider_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.providers import run_provider_command

    return run_provider_command(args)


def _mcp_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.mcp import run_mcp_command

    return run_mcp_command(args)


def _usage_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.usage import run_usage_command

    return run_usage_command(args)

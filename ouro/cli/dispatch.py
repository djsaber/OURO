from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, TypedDict

from ouro.kernel.errors import ConfigError
from ouro.kernel.reasoning import ReasoningRequest

if TYPE_CHECKING:
    from ouro.cli.commands.usage import UsageFilterArgs
    from ouro.config.provider_models import ProviderRuntimeOptions
    from ouro.mcp import MCPServerConfigUpdate


class _OutputOptions(TypedDict):
    home: str | None
    json_mode: bool


def _output_options(args: argparse.Namespace) -> _OutputOptions:
    return {"home": args.home, "json_mode": args.json}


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
    from ouro.cli.commands.run import run_prompt

    prompt = " ".join(args.prompt)
    if not (prompt.strip() or args.skill or args.session_ref or args.resource_ids):
        raise ConfigError("Provide a prompt, --resource, --skill or --session-ref")
    home = args.home
    provider_options = _provider_options(args)
    system_prompt = (
        args.run_system_prompt if args.run_system_prompt is not None else args.system_prompt
    )
    if args.afk and (args.approval_mode is not None or args.unattended is not None):
        raise ConfigError(
            "--afk cannot be combined with --approval-mode or --unattended/--no-unattended"
        )
    return asyncio.run(
        run_prompt(
            prompt,
            json_mode=args.json,
            home=home,
            session_id=args.session_id,
            title=args.title,
            provider_options=provider_options,
            system_prompt=system_prompt,
            queue_mode=args.queue_mode,
            approval_mode="full_auto" if args.afk else args.approval_mode,
            unattended=True if args.afk else args.unattended,
            resource_refs=args.resource_ids,
            skills=args.skill,
            session_refs=args.session_ref,
        )
    )


def _session_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands import sessions as commands

    command = args.session_command
    common = _output_options(args)
    if command == "list":
        return commands.list_sessions(
            **common,
            search=args.search,
            statuses=args.statuses,
            archived=args.archived,
            pinned=args.pinned,
            workspace=args.workspace,
            model=args.model,
            tags=args.tags,
            sort=args.sort,
        )
    if command == "show":
        return commands.show_session(args.session_id, **common)
    if command == "summary":
        return commands.show_session_summaries(args.session_id, **common)
    if command == "context":
        return commands.show_session_context(
            args.session_id, include_content=args.content, **common
        )
    if command == "rename":
        return commands.rename_session(args.session_id, args.title, **common)
    if command == "tags":
        return commands.set_session_tags(args.session_id, args.tags, **common)
    if command == "approval-mode":
        return commands.set_session_approval_mode(args.session_id, args.mode, **common)
    if command == "unattended":
        return commands.set_session_unattended(
            args.session_id, enabled=args.state == "on", **common
        )
    if command == "afk":
        return commands.set_session_afk_mode(args.session_id, enabled=args.state == "on", **common)
    if command in {"archive", "unarchive"}:
        return commands.archive_session(args.session_id, archived=command == "archive", **common)
    if command in {"pin", "unpin"}:
        return commands.pin_session(args.session_id, pinned=command == "pin", **common)
    if command == "branch":
        return commands.branch_session(args.session_id, args.message_id, **common)
    if command == "remove":
        return commands.remove_session(args.session_id, force=args.force, **common)
    if command == "messages":
        return commands.list_session_messages(
            args.session_id, cursor=args.cursor, limit=args.limit, **common
        )
    if command == "compact":
        return asyncio.run(commands.compact_session(args.session_id, **common))
    raise AssertionError(f"unknown session command: {command}")


def _approval_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.approvals import control_run

    return asyncio.run(
        control_run(
            args.command,
            args.session_id,
            run_id=args.run_id,
            reason=getattr(args, "reason", None),
            arguments=getattr(args, "modify", None),
            **_output_options(args),
        )
    )


def _resource_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands.resources import manage_resource

    return asyncio.run(
        manage_resource(
            args.resource_command,
            args.session_id,
            resource_id=getattr(args, "resource_id", None),
            path=getattr(args, "path", None) or getattr(args, "output", None),
            force=getattr(args, "force", False),
            media_type=getattr(args, "media_type", None),
            **_output_options(args),
        )
    )


def _config_command(args: argparse.Namespace) -> int:
    if args.config_command == "prompt":
        from ouro.cli.commands.prompts import run_prompt_command

        return run_prompt_command(args)

    from ouro.cli.commands import config as commands

    common = _output_options(args)
    if args.config_command == "permissions":
        return commands.show_permissions_config(
            tool_name=args.tool,
            plugin_id=args.plugin,
            policy=args.policy,
            reviewer_id=args.reviewer,
            reviewer_timeout=args.reviewer_timeout,
            **common,
        )

    if args.config_command == "skills":
        return commands.show_skill_discovery_config(
            workspace=args.workspace,
            enable_domains=args.enable_domain,
            disable_domains=args.disable_domain,
            enable_granularities=args.enable_granularity,
            disable_granularities=args.disable_granularity,
            **common,
        )

    if args.config_command == "compaction":
        request = {}
        if args.temperature is not None:
            request["temperature"] = args.temperature
        reasoning = _reasoning_request(args)
        if reasoning is not None:
            request["reasoning"] = reasoning
        if hasattr(args, "max_output_tokens"):
            request["max_output_tokens"] = args.max_output_tokens
        return commands.show_compaction_config(
            provider_id=args.provider_id,
            endpoint_id=args.endpoint_id,
            runtime_endpoint=args.runtime_endpoint,
            default_model=args.default_model,
            clear=args.clear,
            **common,
            **request,
        )

    if args.config_command == "tool-execution":
        return commands.show_tool_execution_config(
            mode=args.mode,
            max_concurrency=args.max_concurrency,
            max_output_chars=args.max_output_chars,
            ptc_enabled={"on": True, "off": False}.get(args.ptc),
            ptc_tools=dict(args.ptc_tool),
            **common,
        )

    if args.config_command == "queued-inputs":
        return commands.show_queued_input_config(consumption_mode=args.consumption_mode, **common)

    if args.config_command == "run-budget":
        return commands.show_run_budget_config(
            max_model_rounds=args.max_model_rounds,
            max_input_tokens=args.max_input_tokens,
            max_output_tokens=args.max_output_tokens,
            max_elapsed_seconds=args.max_elapsed_seconds,
            clear=args.clear,
            **common,
        )

    if args.config_command == "agents":
        return commands.show_agent_runtime_config(
            allowed_agent_id_patterns=args.allowed_agent_id_patterns,
            allowed_model_patterns=args.allowed_model_patterns,
            allowed_execution_modes=args.allowed_execution_modes,
            allow_write=args.allow_write,
            allow_mcp=args.allow_mcp,
            **common,
        )

    raise AssertionError(f"unknown config command: {args.config_command}")


def _provider_command(args: argparse.Namespace) -> int:
    if args.provider_command == "auth":
        from ouro.cli.commands.provider_auth import run_provider_auth_command

        return asyncio.run(run_provider_auth_command(args))
    if args.provider_command == "endpoint":
        return _provider_endpoint_command(args)

    from ouro.cli.commands import providers as commands

    common = _output_options(args)
    if args.provider_command == "list":
        return commands.list_provider_configs(**common)
    if args.provider_command == "show":
        return commands.show_provider_config(args.provider_id, **common)
    if args.provider_command == "templates":
        return commands.list_provider_templates(args.template_id, **common)
    if args.provider_command == "reset":
        return commands.mutate_provider_config("reset", args.provider_id, **common)
    if args.provider_command == "restore-template":
        return commands.restore_provider_template(args.template_id, **common)
    if args.provider_command in {"add", "update", "replace"}:
        return commands.mutate_provider_config(
            args.provider_command,
            getattr(args, "provider_id", None),
            display_name=getattr(args, "display_name", None),
            provider_type=getattr(args, "provider_type", None),
            protocol=getattr(args, "protocol", None),
            model=args.model,
            base_url=args.base_url,
            api_path=args.api_path,
            api_key=args.api_key,
            api_key_env=args.api_key_env,
            timeout=args.timeout,
            headers=args.headers,
            provider_options=args.provider_options,
            retry_max_attempts=args.retry_attempts,
            retry_initial_backoff_seconds=args.retry_initial_backoff,
            retry_max_backoff_seconds=args.retry_max_backoff,
            retry_backoff_multiplier=args.retry_backoff_multiplier,
            enabled=args.enabled,
            make_default=args.default,
            **common,
        )
    if args.provider_command == "use":
        return commands.use_provider_config(args.provider_id, **common)
    if args.provider_command == "remove":
        return commands.remove_provider_config(args.provider_id, **common)
    if args.provider_command == "check":
        return asyncio.run(
            commands.check_provider_connection(provider_options=_provider_options(args), **common)
        )
    raise AssertionError(f"unknown provider command: {args.provider_command}")


def _mcp_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands import mcp as commands

    common = _output_options(args)
    if args.mcp_command == "list":
        return commands.list_mcp_configs(**common)
    if args.mcp_command == "show":
        return commands.show_mcp_config(args.server_name, **common)
    if args.mcp_command == "set":
        return commands.set_mcp_config(args.server_name, _mcp_config_update(args), **common)
    if args.mcp_command == "remove":
        return commands.remove_mcp_config(args.server_name, **common)
    if args.mcp_command == "check":
        return asyncio.run(commands.check_mcp_connection(args.server_name, **common))
    raise AssertionError(f"unknown MCP command: {args.mcp_command}")


def _mcp_config_update(args: argparse.Namespace) -> MCPServerConfigUpdate:
    from ouro.mcp import MCPServerConfigUpdate

    values: dict[str, object] = {}
    for argument, field in (
        ("name", "name"),
        ("transport", "transport"),
        ("mcp_executable", "command"),
        ("url", "url"),
        ("enabled", "enabled"),
        ("auto_start", "auto_start"),
        ("auto_reconnect", "auto_reconnect"),
        ("max_reconnect_attempts", "max_reconnect_attempts"),
        ("reconnect_backoff", "reconnect_backoff_seconds"),
        ("timeout", "timeout_seconds"),
        ("health_check_interval", "health_check_interval_seconds"),
        ("trust_annotations", "trust_annotations"),
    ):
        value = getattr(args, argument)
        if value is not None:
            values[field] = value

    if args.policy == "clear":
        values["policy"] = None
    elif args.policy is not None:
        values["policy"] = args.policy

    if args.clear_cwd:
        values["cwd"] = None
    elif args.cwd is not None:
        values["cwd"] = args.cwd

    if args.clear_tool_policies:
        values["tool_policy_overrides"] = {}
    elif args.tool_policies is not None:
        values["tool_policy_changes"] = {
            tool_name: None if policy == "clear" else policy
            for tool_name, policy in args.tool_policies
        }

    for argument, field, empty in (
        ("args", "args", []),
        ("inherit_env", "inherit_env", []),
        ("env", "env", {}),
        ("headers", "headers", {}),
        ("credentials", "credential_refs", {}),
        ("tool_effects", "tool_effect_overrides", {}),
    ):
        supplied = getattr(args, argument)
        if getattr(args, f"clear_{argument}"):
            values[field] = empty
        elif supplied is not None:
            values[field] = dict(supplied) if isinstance(empty, dict) else supplied
    return MCPServerConfigUpdate.model_validate(values)


def _provider_endpoint_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands import providers as commands

    common = _output_options(args)
    if args.endpoint_command == "list":
        return commands.list_provider_endpoints(args.provider_id, **common)
    if args.endpoint_command == "show":
        return commands.show_provider_endpoint(args.provider_id, args.endpoint_id, **common)
    if args.endpoint_command in {"add", "update"}:
        from ouro.cli.commands.provider_parser import ENDPOINT_CAPABILITY_FLAGS

        fields = (
            "display_name",
            "base_url",
            "api_path",
            "temperature",
            "context_window",
            *ENDPOINT_CAPABILITY_FLAGS,
            "request_options",
        )
        changes = {name: getattr(args, name) for name in fields if getattr(args, name) is not None}
        reasoning = args.reasoning_config or args.reasoning_effort_preset
        if reasoning is not None:
            changes["reasoning"] = reasoning
        if hasattr(args, "max_output_tokens"):
            changes["max_output_tokens"] = args.max_output_tokens
        if hasattr(args, "reasoning_text_field"):
            changes["reasoning_text_field"] = (
                None if args.reasoning_text_field == "none" else args.reasoning_text_field
            )
        if args.endpoint_command == "add":
            return commands.create_provider_endpoint(
                args.provider_id,
                model=args.model,
                make_default=args.default,
                **common,
                **changes,
            )
        if args.model is not None:
            changes["model_id"] = args.model
        return commands.update_provider_endpoint(
            args.provider_id,
            args.endpoint_id,
            make_default=args.default,
            **common,
            **changes,
        )
    if args.endpoint_command == "use":
        return commands.use_provider_endpoint(args.provider_id, args.endpoint_id, **common)
    if args.endpoint_command == "remove":
        return commands.remove_provider_endpoint(args.provider_id, args.endpoint_id, **common)
    raise AssertionError(f"unknown provider endpoint command: {args.endpoint_command}")


def _usage_command(args: argparse.Namespace) -> int:
    from ouro.cli.commands import usage as commands

    command = args.usage_command
    common = _output_options(args)
    if command == "summary":
        return commands.summarize_usage(
            **common,
            **_usage_filters(args),
            group_by=tuple(args.group_by or ()),
        )
    if command == "list":
        return commands.list_usage(
            **common,
            **_usage_filters(args),
            limit=args.limit,
            before=args.before,
        )
    if command == "show":
        return commands.show_usage_entry(args.entry_id, **common)
    if command == "modify":
        return commands.modify_usage_entry(
            args.entry_id,
            **common,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cache_read_tokens=args.cache_read_tokens,
            cache_write_tokens=args.cache_write_tokens,
            estimated_cost=args.estimated_cost,
            clear_estimated_cost=args.clear_estimated_cost,
            note=args.note,
        )
    if command == "reset":
        return commands.reset_usage(
            **common,
            **_usage_filters(args),
            force=args.force,
            note=args.note,
        )
    if command == "audit":
        return commands.audit_usage(**common, limit=args.limit, before=args.before)
    raise AssertionError(f"unknown usage command: {command}")


def _usage_filters(args: argparse.Namespace) -> UsageFilterArgs:
    return {
        "since": args.since,
        "until": args.until,
        "provider_ids": args.provider_ids,
        "endpoint_ids": args.endpoint_ids,
        "model_ids": args.model_ids,
        "session_ids": args.session_ids,
        "run_ids": args.run_ids,
        "plugin_ids": args.plugin_ids,
        "purposes": args.purposes,
        "workspaces": args.workspaces,
        "billing_modes": args.billing_modes,
    }


def _provider_options(args: argparse.Namespace) -> ProviderRuntimeOptions:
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
    reasoning = _reasoning_request(args)
    if reasoning is not None:
        values["reasoning_request"] = reasoning
    return ProviderRuntimeOptions.model_validate(values)


def _reasoning_request(args: argparse.Namespace) -> ReasoningRequest | None:
    mode = args.thinking_mode
    effort = args.thinking_effort
    if mode is None and effort is None:
        return None
    try:
        return ReasoningRequest(mode=mode or "default", effort=effort)
    except ValueError as exc:
        raise ConfigError(f"invalid reasoning request: {exc}") from exc

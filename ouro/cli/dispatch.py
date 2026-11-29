from __future__ import annotations

import argparse
import asyncio
from typing import TYPE_CHECKING

from ouro.core.errors import ConfigError
from ouro.core.reasoning import ReasoningRequest
from ouro.deployment import SessionBackend
from ouro.mcp import MCPServerConfigUpdate

if TYPE_CHECKING:
    from ouro.cli.usage_commands import UsageFilterArgs
    from ouro.config.provider_models import ProviderRuntimeOptions


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "run":
        return _run_command(args)
    if args.command == "agent":
        from ouro.cli.agent_commands import run_agent_command

        return asyncio.run(run_agent_command(args))
    if args.command == "session":
        return _session_command(args)
    if args.command == "resource":
        return _resource_command(args)
    if args.command in {"approve", "reject", "abort"}:
        return _approval_command(args)
    if args.command == "config":
        return _config_command(args)
    if args.command == "provider":
        return _provider_command(args)
    if args.command == "mcp":
        return _mcp_command(args)
    if args.command == "plugin":
        from ouro.cli.plugin_commands import run_plugin_command

        return run_plugin_command(args)
    if args.command == "skills":
        return _skills_command(args)
    if args.command == "usage":
        return _usage_command(args)
    if args.command == "data":
        from ouro.cli.data_commands import run_data_command

        return run_data_command(args)
    raise AssertionError(f"unknown command: {args.command}")


def _run_command(args: argparse.Namespace) -> int:
    from ouro.cli.run import run_json, run_print

    prompt = " ".join(args.prompt)
    home = args.run_home or args.home
    provider_options = _provider_options(args, prefix="run_")
    system_prompt = (
        args.run_system_prompt if args.run_system_prompt is not None else args.system_prompt
    )
    run = run_json if args.json_mode else run_print
    return asyncio.run(
        run(
            prompt,
            home=home,
            session_id=args.session_id,
            title=args.title,
            provider_options=provider_options,
            system_prompt=system_prompt,
            queue_mode=args.queue_mode,
            approval_mode="auto" if args.afk else args.approval_mode,
            interaction_mode="unattended" if args.afk else None,
            resource_refs=args.resource_ids,
            session_backend=_selected_session_backend(args, scoped="run_session_backend"),
            task_backend=args.run_task_backend or args.task_backend,
        )
    )


def _session_command(args: argparse.Namespace) -> int:
    from ouro.cli import session_commands as commands

    home = args.home
    command = args.session_command
    session_backend = _selected_session_backend(args)
    if command == "list":
        return commands.list_sessions(
            home=home,
            json_mode=args.json,
            search=args.search,
            statuses=args.statuses,
            archived=args.archived,
            pinned=args.pinned,
            workspace=args.workspace,
            model=args.model,
            tags=args.tags,
            sort=args.sort,
            session_backend=session_backend,
        )
    if command == "show":
        return commands.show_session(
            args.session_id,
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "summary":
        return commands.show_session_summaries(
            args.session_id,
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "context":
        return asyncio.run(
            commands.show_session_context(
                args.session_id,
                include_content=args.content,
                home=home,
                json_mode=args.json,
                session_backend=session_backend,
            )
        )
    if command == "rename":
        return commands.rename_session(
            args.session_id,
            args.title,
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "tags":
        return commands.set_session_tags(
            args.session_id,
            args.tags,
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "approval-mode":
        return commands.set_session_approval_mode(
            args.session_id,
            args.mode,
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "afk":
        return commands.set_session_afk_mode(
            args.session_id,
            enabled=args.state == "on",
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command in {"archive", "unarchive"}:
        return commands.archive_session(
            args.session_id,
            archived=command == "archive",
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command in {"pin", "unpin"}:
        return commands.pin_session(
            args.session_id,
            pinned=command == "pin",
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "branch":
        return commands.branch_session(
            args.session_id,
            args.message_id,
            home=home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "remove":
        return commands.remove_session(
            args.session_id,
            home=home,
            force=args.force,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "messages":
        return commands.list_session_messages(
            args.session_id,
            home=home,
            cursor=args.cursor,
            limit=args.limit,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if command == "compact":
        return asyncio.run(
            commands.compact_session(
                args.session_id,
                home=home,
                json_mode=args.json,
                session_backend=session_backend,
            )
        )
    raise AssertionError(f"unknown session command: {command}")


def _approval_command(args: argparse.Namespace) -> int:
    from ouro.cli import approval_commands as commands

    home = args.home
    session_backend = _selected_session_backend(args)
    if args.command == "approve":
        return asyncio.run(
            commands.approve_tool_command(
                args.session_id,
                home=home,
                run_id=args.run_id,
                arguments_override=args.modify,
                json_mode=args.json,
                session_backend=session_backend,
            )
        )
    if args.command == "reject":
        return asyncio.run(
            commands.reject_tool_command(
                args.session_id,
                home=home,
                run_id=args.run_id,
                reason=args.reason,
                json_mode=args.json,
                session_backend=session_backend,
            )
        )
    if args.command == "abort":
        return asyncio.run(
            commands.abort_run_command(
                args.session_id,
                home=home,
                run_id=args.run_id,
                reason=args.reason,
                json_mode=args.json,
                session_backend=session_backend,
            )
        )
    raise AssertionError(f"unknown approval command: {args.command}")


def _resource_command(args: argparse.Namespace) -> int:
    from ouro.cli import resource_commands as commands

    session_backend = _selected_session_backend(args)
    if args.resource_command == "import":
        return commands.import_resource(
            args.session_id,
            args.path,
            home=args.home,
            media_type=args.media_type,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if args.resource_command == "list":
        return commands.list_resources(
            args.session_id,
            home=args.home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if args.resource_command == "show":
        return commands.show_resource(
            args.session_id,
            args.resource_id,
            home=args.home,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if args.resource_command == "export":
        return commands.export_resource(
            args.session_id,
            args.resource_id,
            args.output,
            home=args.home,
            force=args.force,
            json_mode=args.json,
            session_backend=session_backend,
        )
    if args.resource_command == "remove":
        return commands.remove_resource(
            args.session_id,
            args.resource_id,
            home=args.home,
            force=args.force,
            json_mode=args.json,
            session_backend=session_backend,
        )
    raise AssertionError(f"unknown resource command: {args.resource_command}")


def _selected_session_backend(
    args: argparse.Namespace,
    *,
    scoped: str = "command_session_backend",
) -> SessionBackend | None:
    return getattr(args, scoped, None) or getattr(args, "session_backend", None)


def _config_command(args: argparse.Namespace) -> int:
    if args.config_command == "prompt":
        from ouro.cli.prompt_commands import run_prompt_command

        return run_prompt_command(args)

    from ouro.cli import config_commands as commands

    home = args.home
    if args.config_command == "permissions":
        return commands.show_permissions_config(
            home=home,
            tool_name=args.tool,
            plugin_id=args.plugin,
            mode=args.mode,
            json_mode=args.json,
        )

    if args.config_command == "skills":
        return commands.show_skill_discovery_config(
            home=home,
            enabled=args.discovery_enabled,
            enable_sources=args.enable_source,
            disable_sources=args.disable_source,
            json_mode=args.json,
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
            home=home,
            provider_id=args.provider_id,
            endpoint_id=args.endpoint_id,
            runtime_endpoint=args.runtime_endpoint,
            default_model=args.default_model,
            clear=args.clear,
            json_mode=args.json,
            **request,
        )

    if args.config_command == "tool-execution":
        return commands.show_tool_execution_config(
            home=home,
            mode=args.mode,
            max_concurrency=args.max_concurrency,
            max_output_chars=args.max_output_chars,
            json_mode=args.json,
        )

    if args.config_command == "queued-inputs":
        return commands.show_queued_input_config(
            home=home,
            consumption_mode=args.consumption_mode,
            json_mode=args.json,
        )

    if args.config_command == "run-budget":
        return commands.show_run_budget_config(
            home=home,
            max_model_rounds=args.max_model_rounds,
            max_input_tokens=args.max_input_tokens,
            max_output_tokens=args.max_output_tokens,
            max_elapsed_seconds=args.max_elapsed_seconds,
            clear=args.clear,
            json_mode=args.json,
        )

    if args.config_command == "agents":
        return commands.show_agent_runtime_config(
            home=home,
            expected_revision=args.expected_revision,
            allowed_agent_id_patterns=args.allowed_agent_id_patterns,
            allowed_model_patterns=args.allowed_model_patterns,
            allowed_execution_modes=args.allowed_execution_modes,
            allow_write=args.allow_write,
            allow_mcp=args.allow_mcp,
            json_mode=args.json,
        )

    raise AssertionError(f"unknown config command: {args.config_command}")


def _provider_command(args: argparse.Namespace) -> int:
    if args.provider_command == "auth":
        from ouro.cli.provider_auth_commands import run_provider_auth_command

        return asyncio.run(run_provider_auth_command(args))
    if args.provider_command == "endpoint":
        return _provider_endpoint_command(args, home=args.home)

    from ouro.cli import provider_commands as commands

    home = args.home
    if args.provider_command == "list":
        return commands.list_provider_configs(home=home, json_mode=args.json)
    if args.provider_command == "show":
        return commands.show_provider_config(args.provider_id, home=home, json_mode=args.json)
    if args.provider_command == "templates":
        return commands.list_provider_templates(args.template_id, home=home, json_mode=args.json)
    if args.provider_command == "restore-template":
        return commands.restore_provider_template(args.template_id, home=home, json_mode=args.json)
    if args.provider_command in {"add", "update", "replace"}:
        return commands.mutate_provider_config(
            args.provider_command,
            getattr(args, "provider_id", None),
            home=home,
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
            json_mode=args.json,
        )
    if args.provider_command == "use":
        return commands.use_provider_config(args.provider_id, home=home, json_mode=args.json)
    if args.provider_command == "remove":
        return commands.remove_provider_config(args.provider_id, home=home, json_mode=args.json)
    if args.provider_command == "check":
        return asyncio.run(
            commands.check_provider_connection(
                home=home,
                provider_options=_provider_options(args, prefix="provider_check_"),
                json_mode=args.json,
            )
        )
    raise AssertionError(f"unknown provider command: {args.provider_command}")


def _mcp_command(args: argparse.Namespace) -> int:
    from ouro.cli import mcp_commands as commands

    home = args.home
    if args.mcp_command == "list":
        return commands.list_mcp_configs(home=home, json_mode=args.json)
    if args.mcp_command == "show":
        return commands.show_mcp_config(args.server_name, home=home, json_mode=args.json)
    if args.mcp_command == "set":
        return commands.set_mcp_config(
            args.server_name,
            _mcp_config_update(args),
            home=home,
            json_mode=args.json,
        )
    if args.mcp_command == "remove":
        return commands.remove_mcp_config(args.server_name, home=home, json_mode=args.json)
    if args.mcp_command == "check":
        return asyncio.run(
            commands.check_mcp_connection(args.server_name, home=home, json_mode=args.json)
        )
    raise AssertionError(f"unknown MCP command: {args.mcp_command}")


def _mcp_config_update(args: argparse.Namespace) -> MCPServerConfigUpdate:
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
        ("permission_mode", "permission_mode"),
    ):
        value = getattr(args, argument)
        if value is not None:
            values[field] = value

    if args.clear_cwd:
        values["cwd"] = None
    elif args.cwd is not None:
        values["cwd"] = args.cwd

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


def _provider_endpoint_command(
    args: argparse.Namespace,
    *,
    home: str | None,
) -> int:
    from ouro.cli import provider_commands as commands

    if args.endpoint_command == "list":
        return commands.list_provider_endpoints(args.provider_id, home=home, json_mode=args.json)
    if args.endpoint_command == "show":
        return commands.show_provider_endpoint(
            args.provider_id,
            args.endpoint_id,
            home=home,
            json_mode=args.json,
        )
    if args.endpoint_command in {"add", "update"}:
        fields = (
            "display_name",
            "base_url",
            "api_path",
            "temperature",
            "context_window",
            "supports_tools",
            "supports_image_input",
            "supports_audio_input",
            "supports_video_input",
            "supports_inline_system_messages",
            "supports_streaming",
            "supports_structured_output",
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
                home=home,
                model=args.model,
                make_default=args.default,
                json_mode=args.json,
                **changes,
            )
        if args.model is not None:
            changes["model_id"] = args.model
        return commands.update_provider_endpoint(
            args.provider_id,
            args.endpoint_id,
            home=home,
            make_default=args.default,
            json_mode=args.json,
            **changes,
        )
    if args.endpoint_command == "use":
        return commands.use_provider_endpoint(
            args.provider_id,
            args.endpoint_id,
            home=home,
            json_mode=args.json,
        )
    if args.endpoint_command == "remove":
        return commands.remove_provider_endpoint(
            args.provider_id,
            args.endpoint_id,
            home=home,
            json_mode=args.json,
        )
    raise AssertionError(f"unknown provider endpoint command: {args.endpoint_command}")


def _skills_command(args: argparse.Namespace) -> int:
    from ouro.cli import skills as commands

    home = args.home
    if args.skills_command == "list":
        return commands.list_skills(
            home=home,
            json_mode=args.json,
            include_disabled=args.skills_all,
        )
    if args.skills_command == "show":
        return commands.show_skill(args.skill_name, home=home, json_mode=args.json)
    if args.skills_command == "roots":
        return commands.show_skill_roots(home=home, json_mode=args.json)
    if args.skills_command == "prompt":
        return commands.show_skills_prompt(home=home, json_mode=args.json)
    if args.skills_command == "validate":
        return commands.validate_skills(args.path, home=home, json_mode=args.json)
    if args.skills_command == "install":
        return commands.install_skills(
            args.source,
            home=home,
            scope=args.scope,
            selector=args.skill_selector,
            install_all=args.install_all,
            force=args.force,
            ref=args.ref,
            json_mode=args.json,
        )
    if args.skills_command == "update":
        return commands.update_skill(args.skill_name, home=home, json_mode=args.json)
    if args.skills_command == "remove":
        return commands.remove_skill(
            args.skill_name,
            home=home,
            force=args.force,
            json_mode=args.json,
        )
    if args.skills_command in {"enable", "disable"}:
        return commands.set_skill_enabled(
            args.skill_name,
            enabled=args.skills_command == "enable",
            home=home,
            json_mode=args.json,
        )
    raise AssertionError(f"unknown skills command: {args.skills_command}")


def _usage_command(args: argparse.Namespace) -> int:
    from ouro.cli import usage_commands as commands

    command = args.usage_command
    common = {"home": args.home, "json_mode": args.json}
    if command == "summary":
        return commands.summarize_usage(
            home=args.home,
            json_mode=args.json,
            **_usage_filters(args),
            group_by=tuple(args.group_by or ()),
        )
    if command == "list":
        return commands.list_usage(
            home=args.home,
            json_mode=args.json,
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
            home=args.home,
            json_mode=args.json,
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


def _provider_options(args: argparse.Namespace, *, prefix: str = "") -> ProviderRuntimeOptions:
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
        "supports_tools",
        "supports_image_input",
        "supports_audio_input",
        "supports_video_input",
        "supports_inline_system_messages",
        "supports_streaming",
        "supports_structured_output",
    )
    values = {
        name: value for name in fields if (value := _argument_value(args, prefix, name)) is not None
    }
    if hasattr(args, f"{prefix}max_output_tokens"):
        values["max_output_tokens"] = getattr(args, f"{prefix}max_output_tokens")
    reasoning = _reasoning_request(args, prefix=prefix)
    if reasoning is not None:
        values["reasoning_request"] = reasoning
    return ProviderRuntimeOptions.model_validate(values)


def _reasoning_request(
    args: argparse.Namespace,
    *,
    prefix: str = "",
) -> ReasoningRequest | None:
    mode = _argument_value(args, prefix, "thinking_mode")
    effort = _argument_value(args, prefix, "thinking_effort")
    if mode is None and effort is None:
        return None
    try:
        return ReasoningRequest(mode=mode or "default", effort=effort)
    except ValueError as exc:
        raise ConfigError(f"invalid reasoning request: {exc}") from exc


def _argument_value(
    args: argparse.Namespace,
    prefix: str,
    name: str,
):
    prefixed = getattr(args, f"{prefix}{name}", None)
    return prefixed if prefixed is not None else getattr(args, name, None)

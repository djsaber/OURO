from __future__ import annotations

import asyncio
import json
from argparse import Namespace
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path

from ouro.application.contracts.plugin_configuration import (
    PluginConfigurationCandidate,
    PluginConfigurationPreview,
    PluginConfigurationResult,
    parse_credential_bindings,
)
from ouro.application.contracts.plugins import PluginActionResult, PluginCommandView
from ouro.application.plugins.configuration import (
    PluginConfigurationConflictError,
    PluginConfigurationValidationError,
)
from ouro.application.plugins.service import PluginService
from ouro.cli.output import print_json
from ouro.core.base import OuroModel
from ouro.core.errors import OuroError
from ouro.core.redaction import redact_text
from ouro.local_application import (
    build_local_plugin_maintenance_service,
    build_local_plugin_service,
    open_local_plugins,
    resolve_local_home,
)
from ouro.local_permissions import reject_link, restrict_to_user


def run_plugin_command(args: Namespace) -> int:
    try:
        return _run_plugin_command(args)
    except PluginConfigurationValidationError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": {
                            "code": "invalid_configuration",
                            "issues": [issue.model_dump() for issue in exc.issues],
                        }
                    }
                )
            )
            return 1
        raise OuroError(str(exc)) from None
    except PluginConfigurationConflictError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": {
                            "code": "configuration_conflict",
                            "plugin_id": exc.plugin_id,
                            "package_digest": exc.package_digest,
                            "current_revision_id": exc.current_revision_id,
                        }
                    }
                )
            )
            return 1
        raise OuroError(str(exc)) from None
    except OuroError:
        raise
    except Exception as exc:
        raise OuroError(redact_text(str(exc))) from exc


def _run_plugin_command(args: Namespace) -> int:
    command = args.plugin_command
    home = resolve_local_home(args.home)
    if command in {"purge-data", "maintain", "gc"}:
        service = build_local_plugin_maintenance_service(home, session_backend=args.session_backend)
        if command == "purge-data":
            return _emit(service.purge_data(args.plugin_id), json_mode=args.json)
        if command == "maintain":
            result = asyncio.run(
                service.maintain_data(args.plugin_id, args.execute, timeout_seconds=args.timeout)
            )
            _emit(result, json_mode=args.json)
            return 0 if result.status == "succeeded" else 1
        removed = service.gc()
        if args.json:
            print_json({"removed": removed})
        else:
            print(f"Removed {len(removed)} unreferenced plugin paths.")
        return 0

    if command == "scaffold":
        return _emit(
            build_local_plugin_service(home).scaffold(
                args.destination,
                plugin_id=args.plugin_id,
                name=args.name,
                namespace=args.namespace,
            ),
            json_mode=args.json,
        )
    if command == "validate":
        validation = build_local_plugin_service(home).validate(
            args.source, ref=args.ref, subdirectory=args.subdirectory
        )
        return _emit(validation, json_mode=args.json)
    if command == "import-report":
        return _emit(
            build_local_plugin_service(home).import_compatibility(args.source), json_mode=args.json
        )
    if command == "list":
        return _emit_many(build_local_plugin_service(home).list(), json_mode=args.json)
    if command == "show":
        return _emit(build_local_plugin_service(home).show(args.plugin_id), json_mode=args.json)
    if command == "configuration":
        view = build_local_plugin_service(home).configuration(
            args.plugin_id, package_digest=args.digest
        )
        if args.export_path:
            export_path = Path(args.export_path)
            reject_link(export_path)
            export_path.touch(mode=0o600, exist_ok=True)
            restrict_to_user(export_path)
            export_path.write_text(
                view.candidate().model_dump_json(indent=2, context={"include_secrets": True})
                + "\n",
                encoding="utf-8",
            )
        return _emit(view, json_mode=args.json)
    if command == "install":
        install_result = build_local_plugin_service(home).install(
            args.source,
            ref=args.ref,
            subdirectory=args.subdirectory,
            request_id=args.request_id,
            preview=args.preview,
        )
        return _emit(install_result, json_mode=args.json)
    if command == "configure":
        service = build_local_plugin_service(home)
        candidate = _configuration_candidate(service, args)
        preview = service.preview_configuration(candidate)
        if args.preview or not preview.valid:
            _emit(preview, json_mode=args.json)
            return 0 if preview.valid else 1
        if preview.scope == "current_host":
            configured = asyncio.run(_configure_live_plugin(home, args, candidate))
        else:
            configured = asyncio.run(service.configure(candidate, request_id=args.request_id))
        return _emit(configured, json_mode=args.json)
    if command == "update":
        updated = asyncio.run(
            build_local_plugin_service(home).update(
                args.plugin_id,
                args.source,
                ref=args.ref,
                subdirectory=args.subdirectory,
                request_id=args.request_id,
            )
        )
        return _emit(updated, json_mode=args.json)
    return asyncio.run(_live_plugin_command(home, args))


async def _configure_live_plugin(
    home: Path, args: Namespace, candidate: PluginConfigurationCandidate
) -> PluginConfigurationResult:
    async with _plugin_session(home, quiet=args.json) as service:
        return await service.configure(candidate, request_id=args.request_id)


async def _live_plugin_command(home: Path, args: Namespace) -> int:
    command = args.plugin_command
    async with _plugin_session(home, quiet=args.json) as service:
        result: OuroModel | list[PluginCommandView]
        match command:
            case "commands":
                result = service.list_commands()
            case "run-command":
                result = await service.execute_command(
                    args.command_id,
                    args.argument,
                    session_id=args.session_id,
                    workspace=args.workspace,
                )
            case "enable":
                result = await service.enable(args.plugin_id)
            case "disable":
                result = await service.disable(args.plugin_id)
            case "restart":
                result = await service.restart(args.plugin_id)
            case "check":
                result = service.check(args.plugin_id)
            case "select":
                result = await service.select(
                    args.plugin_id, args.digest, expected_digest=args.expected_digest
                )
            case "rollback":
                result = await service.rollback(args.plugin_id, args.digest)
            case "reload":
                result = await service.reload(
                    args.plugin_id,
                    args.source,
                    ref=args.ref,
                    subdirectory=args.subdirectory,
                    request_id=args.request_id,
                )
            case "remove":
                result = await service.remove(
                    args.plugin_id,
                    package_digest=args.digest,
                    purge_data=args.purge_data,
                    request_id=args.request_id,
                )
            case _:
                raise AssertionError(f"unknown live plugin command: {command}")
    if isinstance(result, list):
        return _emit_many(result, json_mode=args.json)
    return _emit(result, json_mode=args.json)


def _configuration_candidate(service: PluginService, args) -> PluginConfigurationCandidate:
    if args.file:
        if args.credentials is not None:
            raise ValueError("--file already contains credential references")
        candidate = PluginConfigurationCandidate.model_validate_json(
            Path(args.file).read_text(encoding="utf-8")
        )
        if candidate.plugin_id != args.plugin_id or (
            args.digest is not None and candidate.package_digest != args.digest
        ):
            raise ValueError("Configuration file target does not match the command target")
        if (
            args.expected_revision is not None
            and args.expected_revision != candidate.expected_configuration_revision_id
        ):
            raise ValueError("Configuration file baseline does not match --expected-revision")
        return candidate
    view = service.configuration(args.plugin_id, package_digest=args.digest)
    if args.values is None and (view.schema_document is not None or args.credentials is None):
        raise ValueError(
            "Provide --values or --file; credential-only plugins may use --credentials"
        )
    candidate = view.candidate(
        values=_json_object(args.values, option="--values") if args.values is not None else {},
        credential_refs=parse_credential_bindings(
            _json_object(args.credentials, option="--credentials")
        )
        if args.credentials is not None
        else {},
    )
    if args.expected_revision is not None:
        candidate.expected_configuration_revision_id = args.expected_revision
    return candidate


@asynccontextmanager
async def _plugin_session(home: Path, *, quiet: bool) -> AsyncGenerator[PluginService]:
    """Keep plugin stdout out of the CLI's machine-readable JSON channel."""

    output = redirect_stdout(StringIO()) if quiet else nullcontext()
    with output:
        async with open_local_plugins(home) as service:
            yield service


def _json_object(value: str, *, option: str) -> dict[str, object]:
    try:
        raw = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{option} must be a JSON object: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{option} must be a JSON object")
    return {str(key): item for key, item in raw.items()}


def _emit(value, *, json_mode: bool) -> int:
    if json_mode:
        print(value.model_dump_json(exclude_none=True))
    elif isinstance(value, PluginConfigurationResult):
        print(f"configure: {value.plugin_id}: {value.outcome} ({value.status}, {value.scope})")
        for diagnostic in value.diagnostics:
            print(f"[{diagnostic.severity}] {diagnostic.code}: {diagnostic.message}")
    elif isinstance(value, PluginConfigurationPreview):
        print(f"configuration preview: {'valid' if value.valid else 'invalid'} ({value.scope})")
        for issue in value.issues:
            print(f"{issue.path}: {issue.code}: {issue.message}")
    elif isinstance(value, PluginActionResult):
        suffix = f" ({value.package_digest})" if value.package_digest else ""
        print(f"{value.action}: {value.plugin_id}: {value.status}{suffix}")
        for diagnostic in value.diagnostics:
            print(f"[{diagnostic.severity}] {diagnostic.code}: {diagnostic.message}")
        if value.retained_by:
            print("Package code retained by: " + ", ".join(value.retained_by))
    else:
        print_json(value.model_dump(mode="json", exclude_none=True), indent=2)
    return 0


def _emit_many(values: Sequence[OuroModel], *, json_mode: bool) -> int:
    if json_mode:
        print_json([value.model_dump(mode="json", exclude_none=True) for value in values])
    else:
        for value in values:
            raw = value.model_dump(mode="json", exclude_none=True)
            if "command_id" in raw:
                parts = [raw.get("command_id", "")]
                if raw.get("usage"):
                    parts[0] = f"{parts[0]} {raw['usage']}"
                parts.append(raw.get("description", ""))
                print("\t".join(parts))
                continue
            print(
                f"{raw.get('plugin_id', '')}\t{raw.get('version', '')}\t"
                f"{raw.get('status', '')}\t{raw.get('package_digest', '')}"
            )
    return 0

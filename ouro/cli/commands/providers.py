from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Literal, Unpack

from ouro.bootstrap import build_configuration
from ouro.cli.io import print_json, report_error, reports_ouro_errors
from ouro.config import ProviderProtocol, ProviderType
from ouro.config.endpoints import EndpointChanges, EndpointOptions
from ouro.config.provider_models import ProviderRuntimeOptions, is_plugin_protocol
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.views import (
    ProviderEditOptions,
    ProviderEndpointView,
    ProviderTemplateView,
    ProviderView,
)
from ouro.kernel.errors import ConfigError, OuroError
from ouro.local import resolve_home
from ouro.server.client import EngineClient


async def check_provider_connection(
    *,
    home: str | Path | None = None,
    provider_options: ProviderRuntimeOptions | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import check_wire_provider

    try:
        root = resolve_home(home)
        requested = provider_options or ProviderRuntimeOptions()
        build_configuration(root).models.provider(requested.provider_id)
        options = ProviderConfigManager(root).resolve_runtime_options(requested)
        if options.protocol and is_plugin_protocol(options.protocol):
            async with await EngineClient.connect(root) as client:
                check = await client.request(
                    "POST",
                    "/v1/providers/check",
                    route=options.provider_id,
                    options=requested.model_dump(mode="json", exclude_unset=True),
                )
            result = {
                "provider_id": options.provider_id,
                "model_id": options.model,
                "error_code": None,
                "metadata": {"endpoint_id": options.endpoint_id} if options.endpoint_id else {},
                **check,
            }
        else:
            result = (await check_wire_provider(root, options)).model_dump(mode="json")
    except OuroError as exc:
        return report_error(exc, json_mode=json_mode)

    if json_mode:
        print_json({"status": "ok" if result["ok"] else "failed", **result})
    else:
        target = _checked_target_label(
            result["provider_id"], options.endpoint_id, result["model_id"]
        )
        if result["ok"]:
            print(f"Provider check OK: {target}")
        else:
            print(f"Provider check failed: {target} - {result['message']}", file=sys.stderr)
    return 0 if result["ok"] else 3


@reports_ouro_errors
def list_provider_configs(
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    catalog = build_configuration(home).models.provider_catalog()

    providers = [_provider_to_public(provider) for provider in catalog.providers]
    if json_mode:
        print_json(
            {
                "status": "ok",
                "default": catalog.default_provider_id,
                "config_path": catalog.config_path,
                "providers": providers,
            }
        )
        return 0

    lines = [f"Providers (default: {catalog.default_provider_id or '-'}):"]
    for provider in providers:
        marker = "*" if provider["default"] else "-"
        enabled = "enabled" if provider["enabled"] else "disabled"
        endpoint = provider["default_endpoint"] or "-"
        lines.append(
            f"{marker} {provider['display_name']} ({provider['provider_id']}) "
            f"type={provider['provider_type']} "
            f"protocol={provider['protocol']} "
            f"endpoint={endpoint} endpoints={provider['endpoint_count']} {enabled}"
        )
    print("\n".join(lines))
    return 0


@reports_ouro_errors
def list_provider_templates(
    template_id: str | None = None,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    facade = build_configuration(home)
    catalog = facade.models.provider_template_catalog(template_id)

    public = [_template_to_public(template) for template in catalog.templates]
    if json_mode:
        print_json({"status": "ok", "templates": public, "notices": catalog.notices})
        return 0

    lines = ["Provider templates:"]
    for template in public:
        models = ",".join(endpoint["model_id"] for endpoint in template["endpoints"])
        deprecated = " deprecated" if template.get("deprecated") else ""
        credential = (
            f"env:{template['credential_env']}"
            if template.get("credential_env") is not None
            else "none"
            if template["auth_driver"] == "static"
            else "managed"
        )
        lines.append(
            f"- {template['template_id']} ({template['display_name']}){deprecated} "
            f"type={template['provider_type']} protocol={template['protocol']} "
            f"default={template['default_endpoint']} "
            f"endpoints={len(template['endpoints'])} models={models} "
            f"credential={credential}"
        )
        if template.get("notice"):
            lines.append(f"  {template['notice']}")
    lines.extend(f"! {notice}" for notice in catalog.notices)
    print("\n".join(lines))
    return 0


@reports_ouro_errors
def restore_provider_template(
    template_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    facade = build_configuration(home)
    template = facade.models.restore_provider_template(template_id)

    if json_mode:
        print_json({"status": "ok", "template": _template_to_public(template)})
        return 0

    print(
        f"Restored provider template {template.template_id} "
        f"({template.display_name}) to the inline catalog version."
    )
    return 0


@reports_ouro_errors
def show_provider_config(
    provider_id: str | None = None,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    facade = build_configuration(home)
    provider = facade.models.provider(provider_id)

    public = _provider_to_public(provider)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "config_path": str(facade.models.providers.config_path),
                "provider": public,
            }
        )
        return 0

    print(
        "\n".join(
            [
                f"Provider: {public['display_name']} ({public['provider_id']})",
                f"Type: {public['provider_type']}",
                f"Protocol: {public['protocol']}",
                f"Credential: {public['credential']}",
                f"Timeout: {public['timeout']}",
                "Headers: " + json.dumps(public["headers"], ensure_ascii=False),
                "Request defaults: " + json.dumps(public["provider_options"], ensure_ascii=False),
                f"Enabled: {'yes' if public['enabled'] else 'no'}",
                f"Default provider: {'yes' if public['default'] else 'no'}",
                f"Default endpoint: {public['default_endpoint'] or '-'}",
                f"Endpoints: {public['endpoint_count']}",
                f"Config: {facade.models.providers.config_path}",
                *([public["notice"]] if public.get("notice") else []),
            ]
        )
    )
    return 0


@reports_ouro_errors
def mutate_provider_config(
    operation: Literal["add", "update", "replace", "reset"],
    provider_id: str | None,
    *,
    home: str | Path | None = None,
    display_name: str | None = None,
    provider_type: ProviderType | None = None,
    protocol: ProviderProtocol | None = None,
    model: str | None = None,
    enabled: bool | None = None,
    make_default: bool = False,
    json_mode: bool = False,
    **options: Unpack[ProviderEditOptions],
) -> int:
    facade = build_configuration(home)
    if operation == "reset":
        assert provider_id is not None
        catalog = facade.models.reset_provider(provider_id)
    elif operation == "update":
        if provider_id is None:
            raise AssertionError("provider id is required for update")
        edits = (display_name, model, enabled, *options.values())
        if not make_default and all(value is None for value in edits):
            raise ConfigError(
                "specify a setting to update or use 'provider reset <provider_id>' "
                "to restore the built-in preset"
            )
        catalog = facade.models.update_provider(
            provider_id,
            display_name=display_name,
            model=model,
            enabled=enabled,
            make_default=make_default,
            **options,
        )
    else:
        if provider_type is None:
            raise AssertionError(f"provider type is required for {operation}")
        configured_enabled = True if enabled is None else enabled
        if operation == "add":
            if display_name is None:
                raise AssertionError("provider display name is required for add")
            catalog = facade.models.add_provider(
                display_name=display_name,
                provider_type=provider_type,
                protocol=protocol,
                model=model,
                enabled=configured_enabled,
                make_default=make_default,
                **options,
            )
        else:
            if provider_id is None:
                raise AssertionError("provider id is required for replace")
            replacement_name = display_name or facade.models.provider(provider_id).display_name
            catalog = facade.models.replace_provider(
                provider_id,
                display_name=replacement_name,
                provider_type=provider_type,
                protocol=protocol,
                model=model,
                enabled=configured_enabled,
                make_default=make_default,
                **options,
            )
    changed_provider_id = catalog.changed_provider_id
    assert changed_provider_id is not None
    provider = next(item for item in catalog.providers if item.provider_id == changed_provider_id)

    public = _provider_to_public(provider)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "operation": operation,
                "config_path": catalog.config_path,
                "provider": public,
            }
        )
        return 0
    suffix = " and set as default" if public["default"] else ""
    action = {"add": "added", "update": "updated", "replace": "replaced", "reset": "reset"}[
        operation
    ]
    print(f"Provider {action}: {provider.display_name} ({provider.provider_id}){suffix}")
    if provider.notice:
        print(provider.notice)
    return 0


@reports_ouro_errors
def use_provider_config(
    provider_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    catalog = build_configuration(home).models.use_provider(provider_id)
    provider = next(item for item in catalog.providers if item.provider_id == provider_id)

    public = _provider_to_public(provider)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "default": provider.provider_id,
                "config_path": catalog.config_path,
                "provider": public,
            }
        )
        return 0
    print(f"Default provider: {provider.provider_id}")
    return 0


@reports_ouro_errors
def remove_provider_config(
    provider_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    catalog = build_configuration(home).models.remove_provider(provider_id)

    if json_mode:
        print_json(
            {
                "status": "ok",
                "removed": provider_id,
                "default": catalog.default_provider_id,
                "config_path": catalog.config_path,
            }
        )
        return 0
    print(f"Provider removed: {provider_id}")
    return 0


@reports_ouro_errors
def list_provider_endpoints(
    provider_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    catalog = build_configuration(home).models.endpoint_catalog(provider_id)

    endpoints = [_endpoint_to_public(endpoint) for endpoint in catalog.endpoints]
    if json_mode:
        print_json(
            {
                "status": "ok",
                "provider_id": catalog.provider_id,
                "default_endpoint": catalog.default_endpoint,
                "endpoints": endpoints,
            }
        )
        return 0

    lines = [
        f"Endpoints for {catalog.provider_display_name} ({catalog.provider_id}) "
        f"(default: {catalog.default_endpoint or '-'}):"
    ]
    for endpoint in endpoints:
        marker = "*" if endpoint["default"] else "-"
        lines.append(
            f"{marker} {endpoint.get('display_name') or endpoint['model_id']} "
            f"({endpoint['endpoint_id']}) model={endpoint['model_id']} "
            f"context={endpoint['context_window']}"
        )
    print("\n".join(lines))
    return 0


@reports_ouro_errors
def show_provider_endpoint(
    provider_id: str,
    endpoint_id: str | None = None,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    endpoint = build_configuration(home).models.endpoint(provider_id, endpoint_id)

    public = _endpoint_to_public(endpoint)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "provider_id": provider_id,
                "endpoint": public,
            }
        )
        return 0
    lines = [f"Endpoint: {provider_id}/{endpoint.endpoint_id}"]
    for key, value in public.items():
        if key not in {"endpoint_id", "request_options", "metadata"}:
            lines.append(f"{key}: {value}")
    lines.append(
        "request_options: " + json.dumps(public.get("request_options", {}), ensure_ascii=False)
    )
    print("\n".join(lines))
    return 0


@reports_ouro_errors
def create_provider_endpoint(
    provider_id: str,
    *,
    home: str | Path | None = None,
    model: str,
    make_default: bool = False,
    json_mode: bool = False,
    **options: Unpack[EndpointOptions],
) -> int:
    endpoint = build_configuration(home).models.create_endpoint(
        provider_id, model=model, make_default=make_default, **options
    )

    public = _endpoint_to_public(endpoint)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "provider_id": provider_id,
                "endpoint": public,
            }
        )
        return 0
    print(
        f"Endpoint added: {endpoint.display_name or endpoint.model_id} "
        f"({provider_id}/{endpoint.endpoint_id})"
    )
    return 0


@reports_ouro_errors
def update_provider_endpoint(
    provider_id: str,
    endpoint_id: str,
    *,
    home: str | Path | None = None,
    make_default: bool = False,
    json_mode: bool = False,
    **changes: Unpack[EndpointChanges],
) -> int:
    catalog = build_configuration(home).models.update_endpoint(
        provider_id, endpoint_id, make_default=make_default, **changes
    )
    endpoint = next(item for item in catalog.endpoints if item.endpoint_id == endpoint_id)

    public = _endpoint_to_public(endpoint)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "provider_id": provider_id,
                "endpoint": public,
            }
        )
        return 0
    print(
        f"Endpoint updated: {endpoint.display_name or endpoint.model_id} "
        f"({provider_id}/{endpoint_id})"
    )
    return 0


@reports_ouro_errors
def use_provider_endpoint(
    provider_id: str,
    endpoint_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    catalog = build_configuration(home).models.use_endpoint(provider_id, endpoint_id)
    endpoint = next(item for item in catalog.endpoints if item.endpoint_id == endpoint_id)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "provider_id": provider_id,
                "default_endpoint": endpoint.endpoint_id,
            }
        )
        return 0
    print(f"Default endpoint: {provider_id}/{endpoint.endpoint_id}")
    return 0


@reports_ouro_errors
def remove_provider_endpoint(
    provider_id: str,
    endpoint_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    facade = build_configuration(home)
    catalog = facade.models.remove_endpoint(provider_id, endpoint_id)
    providers = facade.models.provider_catalog()
    if json_mode:
        print_json(
            {
                "status": "ok",
                "provider_id": provider_id,
                "removed": endpoint_id,
                "default_endpoint": catalog.default_endpoint,
                "default_provider": providers.default_provider_id,
            }
        )
        return 0
    print(
        f"Endpoint removed: {provider_id}/{endpoint_id} "
        f"(default provider: {providers.default_provider_id or '-'})"
    )
    return 0


def _provider_to_public(provider: ProviderView) -> dict[str, Any]:
    return {
        "provider_id": provider.provider_id,
        "display_name": provider.display_name,
        "provider_type": provider.provider_type,
        "protocol": provider.protocol,
        "auth_driver": provider.auth_driver,
        "notice": provider.notice,
        "credential": provider.credential.reference,
        "enabled": provider.enabled,
        "timeout": provider.timeout,
        "base_url": provider.base_url,
        "api_path": provider.api_path,
        "headers": provider.headers,
        "provider_options": provider.provider_options,
        "default": provider.default,
        "default_endpoint": provider.default_endpoint,
        "endpoint_count": provider.endpoint_count,
        "endpoints": [_endpoint_to_public(endpoint) for endpoint in provider.endpoints],
        "template": (
            {
                "template_id": provider.template_id,
                "origin": provider.template_origin,
                "revision": provider.template_revision,
            }
            if provider.template_id is not None
            else None
        ),
    }


def _endpoint_to_public(endpoint: ProviderEndpointView) -> dict[str, Any]:
    return endpoint.model_dump(mode="json", exclude_none=True)


def _template_to_public(template: ProviderTemplateView) -> dict[str, Any]:
    public = template.model_dump(mode="json", exclude_none=True)
    public["endpoint_count"] = template.endpoint_count
    return public


def _checked_target_label(
    provider_id: str,
    endpoint_id: str | None,
    model_id: str | None,
) -> str:
    parts = [provider_id]
    if endpoint_id:
        parts.append(endpoint_id)
    if model_id and model_id != endpoint_id:
        parts.append(model_id)
    return "/".join(parts)

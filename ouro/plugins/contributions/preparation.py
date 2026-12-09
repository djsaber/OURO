"""Coordinate contribution validation and preparation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.core.request_providers import RequestProviderRegistration
from ouro.plugins.contributions.models import (
    ContributionOwner,
    PluginContributions,
    PreparedContributionSet,
)
from ouro.plugins.contributions.preparation_rules import PreparationContext
from ouro.plugins.manifest import PluginManifest
from ouro.tools.base import Tool


def prepare_contributions(
    manifest: PluginManifest,
    owner: ContributionOwner,
    contributions: PluginContributions,
    *,
    resource_skills: tuple[PluginSkillPackage, ...] = (),
    discovered_tools: tuple[Tool, ...] = (),
    mcp_server_ids: tuple[str, ...] = (),
) -> PreparedContributionSet:
    from ouro.plugins.contributions.inventory import contribution_type_adapters

    context = PreparationContext(
        manifest=manifest,
        contributions=contributions,
        owner=owner,
        resource_skills=resource_skills,
        discovered_tools=discovered_tools,
    )
    items: dict[str, Any] = {}
    request_providers: dict[str, tuple[RequestProviderRegistration, ...]] = {}
    optional: set[str] = set()
    for family in contribution_type_adapters():
        if family.preparation is None:
            continue
        registrations = family.preparation(context)
        if family.request_registry is None:
            items[family.kind] = registrations
        else:
            request_providers[family.kind] = cast(
                tuple[RequestProviderRegistration, ...], registrations
            )
        optional.update(
            f"{owner.plugin_id}/{family.kind}/{declaration.id}"
            for declaration in getattr(manifest.contributes, family.kind)
            if declaration.optional
        )
    prepared = PreparedContributionSet(
        owner=owner, mcp_server_ids=mcp_server_ids, request_providers=request_providers, **items
    )
    if optional:
        optional.difference_update(prepared.identities())
        reasons = tuple(sorted(name.split("/", 1)[1] for name in optional))
        return replace(prepared, degraded_reasons=reasons)
    return prepared

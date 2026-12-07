"""Coordinate contribution validation and preparation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.plugins.contributions.models import (
    ContributionOwner,
    PluginContributions,
    PreparedContributionSet,
)
from ouro.plugins.contributions.preparation_rules import PreparationContext
from ouro.plugins.lifecycle.candidates import PluginRuntimeCandidate
from ouro.plugins.models import PluginGenerationRecord
from ouro.tools.base import Tool


def prepare_contributions(
    candidate: PluginRuntimeCandidate,
    generation: PluginGenerationRecord,
    contributions: PluginContributions,
    *,
    resource_skills: tuple[PluginSkillPackage, ...] = (),
    discovered_tools: tuple[Tool, ...] = (),
    mcp_server_ids: tuple[str, ...] = (),
) -> PreparedContributionSet:
    from ouro.plugins.contributions.inventory import contribution_type_adapters

    manifest = candidate.manifest
    owner = ContributionOwner(
        plugin_id=candidate.plugin_id,
        plugin_class=candidate.plugin_class,
        release_id=candidate.release_id,
        generation_id=generation.generation_id,
        package_digest=candidate.package_digest,
    )
    context = PreparationContext(
        manifest=manifest,
        contributions=contributions,
        owner=owner,
        resource_skills=resource_skills,
        discovered_tools=discovered_tools,
    )
    items: dict[str, Any] = {}
    optional: set[str] = set()
    for family in contribution_type_adapters():
        if family.preparation is None:
            continue
        items[family.kind] = family.preparation(context)
        optional.update(
            f"{owner.plugin_id}/{family.kind}/{declaration.id}"
            for declaration in getattr(manifest.contributes, family.kind)
            if declaration.optional
        )
    prepared = PreparedContributionSet(owner=owner, mcp_server_ids=mcp_server_ids, **items)
    if optional:
        optional.difference_update(prepared.identities())
        reasons = tuple(sorted(name.split("/", 1)[1] for name in optional))
        return replace(prepared, degraded_reasons=reasons)
    return prepared

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ouro.config.presentation import configuration_change
from ouro.config.skills import SKILL_DOMAINS, SKILL_GRANULARITIES, SkillDiscoveryConfig
from ouro.config.views import (
    ConfigurationChange,
    SkillCatalogView,
    SkillDiagnosticView,
    SkillLoadingView,
    SkillPolicyView,
    SkillRootView,
    SkillToggleView,
    SkillView,
)
from ouro.skills import SkillCatalog, SkillDiagnostic, SkillMetadata
from ouro.skills.context import SkillRoot


def skill_loading_view(config: SkillDiscoveryConfig) -> SkillLoadingView:
    return SkillLoadingView(
        domains={key: key not in config.disabled_domains for key in SKILL_DOMAINS},
        granularities={
            key: key not in config.disabled_granularities for key in SKILL_GRANULARITIES
        },
    )


def skill_policy_view(
    config: SkillDiscoveryConfig,
    config_path: Path,
    roots: list[SkillRoot],
    diagnostics: list[SkillDiagnostic],
    *,
    change: ConfigurationChange | None = None,
) -> SkillPolicyView:
    return SkillPolicyView(
        config_path=str(config_path),
        disabled_packages=sorted(
            config.disabled_packages, key=lambda item: (item.scope, item.folder)
        ),
        **skill_loading_view(config).model_dump(),
        sources=skill_root_views(roots),
        diagnostics=[skill_diagnostic_view(issue) for issue in diagnostics],
        paths=[item.model_dump(mode="json") for item in config.paths],
        change=change,
    )


def skill_root_views(roots: Iterable[SkillRoot]) -> list[SkillRootView]:
    locations = {(root.scope, root.path): root for root in roots}
    return [
        SkillRootView(
            path=str(root.path),
            source=root.source,
            source_id=root.source_id,
            scope=root.scope,
            origin=root.origin,
            enabled=root.enabled,
            exists=root.path.exists(),
        )
        for root in locations.values()
    ]


def skill_catalog_view(
    roots: list[SkillRoot],
    catalog: SkillCatalog,
) -> SkillCatalogView:
    return SkillCatalogView(
        roots=skill_root_views(roots),
        skills=[skill_view(skill) for skill in catalog.skills],
        diagnostics=[skill_diagnostic_view(item) for item in catalog.diagnostics],
    )


def skill_view(skill: SkillMetadata) -> SkillView:
    return SkillView(
        **skill.model_dump(exclude={"plugin"}),
        plugin_id=skill.plugin.plugin_id if skill.plugin else None,
        plugin_name=skill.plugin.plugin_name if skill.plugin else None,
    )


def skill_diagnostic_view(item: SkillDiagnostic) -> SkillDiagnosticView:
    return SkillDiagnosticView.model_validate(item.model_dump())


def skill_toggle_view(skill: SkillMetadata) -> SkillToggleView:
    return SkillToggleView(
        skill=skill_view(skill),
        change=configuration_change(
            "skills", "enabled" if skill.enabled else "disabled", "next_request"
        ),
    )

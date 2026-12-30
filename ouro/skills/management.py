"""Skill management for a Host's bound sources and one workspace."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ouro.config.presentation import configuration_change
from ouro.config.skills import SkillConfigManager, SkillDiscoveryConfig
from ouro.config.views import (
    LoadedSkillView,
    SkillCatalogView,
    SkillLoadingView,
    SkillPolicyView,
    SkillRootView,
    SkillsPromptView,
    SkillToggleView,
    SkillValidationView,
)
from ouro.kernel.errors import SkillManagementError
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.skill import SkillPackageId, render_agent_skills_prompt
from ouro.kernel.values import Json, JsonObject
from ouro.skills import SkillDirectory, SkillMetadata, available_skills, load_skill_from_metadata
from ouro.skills.activation import resolve_draft_skills
from ouro.skills.context import catalog_from_sources
from ouro.skills.views import (
    skill_catalog_view,
    skill_diagnostic_view,
    skill_loading_view,
    skill_policy_view,
    skill_root_views,
    skill_toggle_view,
    skill_view,
)


@dataclass(frozen=True)
class SkillManagement:
    directory: SkillDirectory
    workspace: Path | str | None

    @property
    def config(self) -> SkillConfigManager:
        return SkillConfigManager(self.directory.home)

    def roots(self, scope: str | None = None) -> list[SkillRootView]:
        roots = self.directory.sources(self.workspace, self.config.discovery())
        return skill_root_views(root for root in roots if scope is None or root.scope == scope)

    def catalog(
        self, *, scope: str | None = None, include_disabled: bool = False
    ) -> SkillCatalogView:
        roots, catalog = self.directory.inspect(
            self.workspace, scope=scope, include_disabled=include_disabled
        )
        return skill_catalog_view(roots, catalog)

    def _entry(self, identity: SkillPackageId) -> SkillMetadata:
        _, catalog = self.directory.inspect(
            self.workspace,
            scope=identity.scope,
            folder=identity.folder,
            include_disabled=True,
        )
        if catalog.skills:
            return catalog.skills[0]
        message = f"skill not found: {identity.scope}/{identity.folder}"
        if catalog.diagnostics:
            issue = catalog.diagnostics[0]
            message += f" ({issue.path}: {issue.message})"
        raise SkillManagementError(message)

    def show(self, identity: SkillPackageId) -> LoadedSkillView:
        loaded = load_skill_from_metadata(self._entry(identity))
        return LoadedSkillView(
            skill=skill_view(loaded.metadata),
            content=loaded.content,
            resources=loaded.resources,
        )

    def set_enabled(self, identity: SkillPackageId, *, enabled: bool) -> SkillToggleView:
        entry = self._entry(identity)
        self.config.set_package_enabled(identity, enabled=enabled)
        return skill_toggle_view(entry.model_copy(update={"enabled": enabled}))

    def prompt(self, scope: str | None = None) -> SkillsPromptView:
        _, catalog = self.directory.inspect(self.workspace, scope=scope, include_disabled=False)
        return SkillsPromptView(
            skill_count=len(catalog.skills), prompt=render_agent_skills_prompt(catalog.skills)
        )

    def validate(
        self, path: str | Path | None = None, *, scope: str | None = None
    ) -> SkillValidationView:
        _, catalog = self.directory.inspect(
            self.workspace, scope=scope, path=path, include_disabled=True
        )
        return SkillValidationView(
            valid=bool(catalog.skills) and not catalog.diagnostics,
            skills=[skill_view(entry) for entry in catalog.skills],
            diagnostics=[skill_diagnostic_view(issue) for issue in catalog.diagnostics],
        )

    def _discovery(
        self, domains: Mapping[str, bool] | None, granularities: Mapping[str, bool] | None
    ) -> SkillDiscoveryConfig:
        if domains or granularities:
            return self.config.update_loading(
                domains=domains or {}, granularities=granularities or {}
            )
        return self.config.discovery()

    def loading(
        self,
        *,
        domains: Mapping[str, bool] | None = None,
        granularities: Mapping[str, bool] | None = None,
    ) -> SkillLoadingView:
        return skill_loading_view(self._discovery(domains, granularities))

    def policy(
        self,
        *,
        domains: Mapping[str, bool] | None = None,
        granularities: Mapping[str, bool] | None = None,
        diagnostics: bool = True,
    ) -> SkillPolicyView:
        policy = self._discovery(domains, granularities)
        change = (
            configuration_change("skills", "discovery_updated", "next_request")
            if domains or granularities
            else None
        )
        roots = self.directory.sources(self.workspace, policy)
        issues = catalog_from_sources(roots, policy, True).diagnostics if diagnostics else []
        return skill_policy_view(policy, self.config.config_path, roots, issues, change=change)


@dataclass(frozen=True, slots=True)
class WorkspaceSkills:
    """Bind each catalog operation to the active plugin declarations."""

    directory: SkillDirectory

    def available(
        self, workspace: str | None, declared: tuple[SkillPackage, ...]
    ) -> tuple[SkillPackage, ...]:
        _, catalog = self.directory.with_declarations(declared).inspect(
            workspace, include_disabled=False
        )
        return available_skills(catalog) + tuple(s for s in declared if not s.owner_id)

    def catalog(
        self,
        workspace: str | None,
        declared: tuple[SkillPackage, ...],
        scope: str | None,
        include_disabled: bool,
    ) -> JsonObject:
        management = SkillManagement(self.directory.with_declarations(declared), workspace)
        return management.catalog(scope=scope, include_disabled=include_disabled).model_dump(
            mode="json"
        )

    def set_enabled(
        self,
        workspace: str | None,
        declared: tuple[SkillPackage, ...],
        identity: SkillPackageId,
        enabled: bool,
    ) -> JsonObject:
        management = SkillManagement(self.directory.with_declarations(declared), workspace)
        return management.set_enabled(identity, enabled=enabled).model_dump(mode="json")

    def resolve(
        self, workspace: str | None, declared: tuple[SkillPackage, ...], skills: list[Json]
    ) -> JsonObject:
        _, catalog = self.directory.with_declarations(declared).inspect(
            workspace, include_disabled=True
        )
        return resolve_draft_skills(catalog, skills)

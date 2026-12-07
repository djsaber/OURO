"""Resource ownership and teardown for a plugin generation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ouro.core.callbacks import run_blocking
from ouro.core.plugin_contracts import PluginSkillPackage
from ouro.plugins.installation.paths import skill_package_directory, skill_package_folder
from ouro.plugins.lifecycle.candidates import PluginRuntimeCandidate
from ouro.plugins.mcp import PluginMCPResource
from ouro.plugins.models import PluginConfigurationRevision, PluginGenerationRecord
from ouro.tools import Tool


@dataclass(frozen=True)
class GenerationResourceRequest:
    candidate: PluginRuntimeCandidate
    generation: PluginGenerationRecord
    package_root: Path
    configuration: PluginConfigurationRevision
    own_resource: Callable[[Any], None]
    credential_resolver: Callable[[str], str | None] | None = None


@dataclass(frozen=True)
class PreparedGenerationResources:
    skills: tuple[PluginSkillPackage, ...] = ()
    discovered_tools: tuple[Tool, ...] = ()
    degraded_reasons: tuple[str, ...] = ()
    mcp_server_ids: tuple[str, ...] = ()

    def merge(self, other: PreparedGenerationResources) -> PreparedGenerationResources:
        return PreparedGenerationResources(
            skills=(*self.skills, *other.skills),
            discovered_tools=(*self.discovered_tools, *other.discovered_tools),
            degraded_reasons=(*self.degraded_reasons, *other.degraded_reasons),
            mcp_server_ids=(*self.mcp_server_ids, *other.mcp_server_ids),
        )


class GenerationResourceAdapter(Protocol):
    @property
    def kind(self) -> str: ...

    async def prepare(
        self,
        request: GenerationResourceRequest,
    ) -> PreparedGenerationResources: ...


@dataclass(frozen=True)
class PluginSkillResourceAdapter:
    kind: str = "skills"

    async def prepare(
        self,
        request: GenerationResourceRequest,
    ) -> PreparedGenerationResources:
        if not request.candidate.manifest.contributes.skills:
            return PreparedGenerationResources()
        return await run_blocking(self._prepare, request)

    def _prepare(self, request: GenerationResourceRequest) -> PreparedGenerationResources:
        candidate = request.candidate
        packages = []
        for declaration in candidate.manifest.contributes.skills:
            directory = skill_package_directory(request.package_root, declaration.path)
            packages.append(
                PluginSkillPackage(
                    plugin_id=candidate.plugin_id,
                    plugin_name=candidate.manifest.name,
                    contribution_id=declaration.id,
                    directory=directory,
                    folder=skill_package_folder(candidate.plugin_id, declaration.path),
                )
            )
        return PreparedGenerationResources(skills=tuple(packages))


@dataclass(frozen=True)
class PluginMCPResourceAdapter:
    kind: str = "mcp_servers"

    async def prepare(
        self,
        request: GenerationResourceRequest,
    ) -> PreparedGenerationResources:
        if not request.candidate.manifest.contributes.mcp_servers:
            return PreparedGenerationResources()
        resource = PluginMCPResource(
            request.candidate.manifest,
            request.package_root,
            resolve_credential=request.credential_resolver,
            credential_bindings=dict(request.configuration.credential_refs),
        )
        request.own_resource(resource)
        tools = await resource.start()
        return PreparedGenerationResources(
            discovered_tools=tools,
            degraded_reasons=tuple(resource.degraded_reasons),
            mcp_server_ids=tuple(sorted(resource.active_server_ids)),
        )


SKILL_RESOURCE_ADAPTER = PluginSkillResourceAdapter()


MCP_RESOURCE_ADAPTER = PluginMCPResourceAdapter()

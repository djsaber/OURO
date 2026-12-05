"""Resource ownership and teardown for a plugin generation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ouro.core.callbacks import run_blocking
from ouro.plugins.installation.paths import resolve_manifest_path
from ouro.plugins.lifecycle.candidates import PluginRuntimeCandidate
from ouro.plugins.mcp import PluginMCPResource
from ouro.plugins.models import PluginConfigurationRevision, PluginGenerationRecord
from ouro.skills import SkillLoader, SkillMetadata
from ouro.skills.models import PluginSkillOwner, skill_document_path
from ouro.skills.parser import read_skill_metadata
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
    skills: tuple[SkillMetadata, ...] = ()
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
        skills: list[SkillMetadata] = []
        for declaration in request.candidate.manifest.contributes.skills:
            declared_path = resolve_manifest_path(
                request.package_root,
                declaration.path,
                allow_directory=True,
            )
            document = skill_document_path(declared_path)
            root = document.parent if document is not None and document.is_file() else declared_path
            documents, issues = SkillLoader(root).document_paths()
            if len(documents) == 1 and not issues:
                entry = read_skill_metadata(documents[0], source="plugin", origin="plugin")
                if isinstance(entry, SkillMetadata):
                    owner = PluginSkillOwner(
                        plugin_id=request.candidate.plugin_id,
                        plugin_name=request.candidate.manifest.name,
                        contribution_id=declaration.id,
                    )
                    skills.append(entry.model_copy(update={"plugin": owner}))
                    continue
                issues.append(entry)
            if not declaration.optional:
                if issues:
                    detail = "\n".join(f"{item.path}: {item.message}" for item in issues)
                    raise ValueError(f"could not load plugin skill {declaration.id}: {detail}")
                raise ValueError(
                    f"plugin skill {declaration.id} must resolve to exactly one skill: "
                    f"{declared_path} (found {len(documents)})"
                )
        return PreparedGenerationResources(skills=tuple(skills))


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

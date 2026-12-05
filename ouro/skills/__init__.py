"""Discover Agent Skills, read their documents, and manage local packages."""

from ouro.skills.context import (
    SkillDirectory,
    SkillRoot,
    available_skills_from_roots,
    default_skill_roots,
    discover_available_skills,
    discover_skill_catalog,
    skill_catalog_from_roots,
)
from ouro.skills.loader import SkillLoader, load_skill_from_metadata, read_skill_document
from ouro.skills.manager import (
    ManagedSkillResult,
    SkillManagementResult,
    SkillManager,
)
from ouro.skills.models import (
    LoadedSkill,
    SkillCatalog,
    SkillDiagnostic,
    SkillMetadata,
    SkillOrigin,
    SkillSource,
)

__all__ = [
    "LoadedSkill",
    "ManagedSkillResult",
    "SkillCatalog",
    "SkillDiagnostic",
    "SkillDirectory",
    "SkillLoader",
    "SkillManagementResult",
    "SkillManager",
    "SkillMetadata",
    "SkillOrigin",
    "SkillRoot",
    "SkillSource",
    "available_skills_from_roots",
    "default_skill_roots",
    "discover_available_skills",
    "discover_skill_catalog",
    "load_skill_from_metadata",
    "read_skill_document",
    "skill_catalog_from_roots",
]

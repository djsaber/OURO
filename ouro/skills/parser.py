"""Read the fields the Host uses to list and select a skill."""

from io import StringIO
from pathlib import Path

import yaml

from ouro.core.input_content import SkillPackageId
from ouro.skills.models import (
    PluginSkillOwner,
    SkillDiagnostic,
    SkillMetadata,
    SkillOrigin,
    SkillSource,
    package_identity,
)

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_INDEX_FIELDS = {"name", "description"}


def _index_fields(text: str) -> dict[str, object] | None:
    """Resolve YAML aliases and merges, interpreting only the two catalog fields."""
    loader = _SAFE_LOADER(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return {}
        if not isinstance(node, yaml.MappingNode):
            return None
        loader.flatten_mapping(node)
        fields: dict[str, object] = {}
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value not in _INDEX_FIELDS:
                continue
            fields[key.value] = None
            if isinstance(value, yaml.ScalarNode) and value.tag == "tag:yaml.org,2002:str":
                fields[key.value] = value.value
        return fields
    finally:
        loader.dispose()


def read_skill_metadata(
    location: Path,
    *,
    source: SkillSource = "user",
    origin: SkillOrigin = "configured",
    identity: SkillPackageId | None = None,
    plugin: PluginSkillOwner | None = None,
    document: str | None = None,
) -> SkillMetadata | SkillDiagnostic:
    identity = identity or package_identity(location)

    def error(code: str, message: str) -> SkillDiagnostic:
        return SkillDiagnostic(
            scope=identity.scope,
            folder=identity.folder,
            level="error",
            code=code,
            message=message,
            path=str(location),
        )

    try:
        # TextIO buffers past the closing delimiter. Only activation decodes the whole document.
        with (
            location.open(encoding="utf-8-sig", errors="surrogateescape")
            if document is None
            else StringIO(document)
        ) as stream:
            if stream.readline().rstrip(" \t\r\n") != "---":
                return error("missing_frontmatter", "SKILL.md must start with YAML frontmatter")
            lines = []
            for line in stream:
                if line.rstrip(" \t\r\n") == "---":
                    break
                lines.append(line)
            else:
                return error("missing_frontmatter", "SKILL.md has an unclosed YAML frontmatter")
        header = _index_fields("".join(lines))
    except (OSError, UnicodeError) as exc:
        return error("read_failed", str(exc))
    except yaml.YAMLError as exc:
        return error("invalid_yaml", str(exc))

    if header is None:
        return error("invalid_frontmatter", "frontmatter must be a mapping")
    name = header.get("name")
    if not isinstance(name, str) or not name.strip():
        return error("missing_name", "frontmatter name is required for skill discovery")
    description = header.get("description")
    if not isinstance(description, str) or not description.strip():
        return error(
            "missing_description", "frontmatter description is required for skill discovery"
        )
    return SkillMetadata(
        name=name.strip(),
        description=description.strip(),
        location=str(location),
        source=source,
        origin=origin,
        plugin=plugin,
        identity=identity,
    )


def read_skill_name(location: Path) -> str | None:
    entry = read_skill_metadata(location)
    return entry.name if isinstance(entry, SkillMetadata) else None

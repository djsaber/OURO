"""Read the fields the Host uses to list and select a skill."""

from pathlib import Path

import yaml

from ouro.skills.models import SkillDiagnostic, SkillMetadata, SkillOrigin, SkillSource

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_INDEX_FIELDS = {"name", "description", "user-invocable", "disable-model-invocation"}


def _index_fields(text: str) -> dict[str, object] | None:
    """Resolve YAML aliases and merges, interpreting only the four Host fields."""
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
            if isinstance(value, yaml.ScalarNode):
                if value.tag == "tag:yaml.org,2002:str":
                    fields[key.value] = value.value
                elif value.tag == "tag:yaml.org,2002:bool":
                    fields[key.value] = loader.bool_values.get(value.value.lower())
        return fields
    finally:
        loader.dispose()


def read_skill_metadata(
    location: Path, *, source: SkillSource = "user", origin: SkillOrigin = "configured"
) -> SkillMetadata | SkillDiagnostic:
    def error(code: str, message: str) -> SkillDiagnostic:
        return SkillDiagnostic(level="error", code=code, message=message, path=str(location))

    try:
        # TextIO buffers past the closing delimiter. Only activation decodes the whole document.
        with location.open(encoding="utf-8-sig", errors="surrogateescape") as stream:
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
        user_invocable=header.get("user-invocable") is not False,
        disable_model_invocation=header.get("disable-model-invocation") is True,
    )


def read_skill_name(location: Path) -> str | None:
    entry = read_skill_metadata(location)
    return entry.name if isinstance(entry, SkillMetadata) else None

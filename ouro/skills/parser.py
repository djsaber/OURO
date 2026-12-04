from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ouro.skills.models import SkillDiagnostic, SkillMetadata, SkillOrigin, SkillSource

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_VALID_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER_BOUNDARY = re.compile(r"^---[ \t]*$", re.MULTILINE)
_STANDARD_FIELDS = {
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
    "user-invocable",
    "disable-model-invocation",
    "argument-hint",
}


@dataclass(frozen=True)
class ParsedSkill:
    metadata: SkillMetadata
    body: str
    raw_content: str


@dataclass(frozen=True)
class SkillParseResult:
    skill: ParsedSkill | None
    diagnostics: tuple[SkillDiagnostic, ...]


class SkillDocumentParser:
    """Parse the standard Agent Skills frontmatter contract without repairing input."""

    def parse(
        self,
        location: str | Path,
        *,
        source: SkillSource = "user",
        origin: SkillOrigin = "configured",
        metadata_only: bool = False,
    ) -> SkillParseResult:
        path = Path(location).expanduser().resolve()
        diagnostics: list[SkillDiagnostic] = []
        try:
            raw = self._read_document(path, metadata_only=metadata_only)
        except (OSError, UnicodeError) as exc:
            return SkillParseResult(
                skill=None,
                diagnostics=(self._error("read_failed", str(exc), path),),
            )

        extracted = self._extract_frontmatter(raw)
        if extracted is None:
            return SkillParseResult(
                skill=None,
                diagnostics=(
                    self._error(
                        "missing_frontmatter",
                        "SKILL.md must start with YAML frontmatter",
                        path,
                    ),
                ),
            )
        yaml_text, body = extracted
        frontmatter, yaml_diagnostics = self._parse_yaml(yaml_text, path)
        diagnostics.extend(yaml_diagnostics)
        if frontmatter is None:
            return SkillParseResult(skill=None, diagnostics=tuple(diagnostics))

        parent_name = path.parent.name
        name = self._optional_text(frontmatter.get("name"))
        if not name:
            diagnostics.append(
                self._error(
                    "missing_name",
                    "frontmatter name is required for skill discovery",
                    path,
                )
            )
            return SkillParseResult(skill=None, diagnostics=tuple(diagnostics))

        description = self._optional_text(frontmatter.get("description"))
        if not description:
            diagnostics.append(
                self._error(
                    "missing_description",
                    "frontmatter description is required for skill discovery",
                    path,
                )
            )
            return SkillParseResult(skill=None, diagnostics=tuple(diagnostics))

        diagnostics.extend(self._name_diagnostics(name, parent_name, path))
        if len(description) > 1024:
            diagnostics.append(
                self._warning(
                    "description_too_long",
                    "description exceeds the Agent Skills 1024 character recommendation",
                    path,
                )
            )

        compatibility = self._optional_text(frontmatter.get("compatibility"))
        if compatibility and len(compatibility) > 500:
            diagnostics.append(
                self._warning(
                    "compatibility_too_long",
                    "compatibility exceeds the Agent Skills 500 character recommendation",
                    path,
                )
            )

        metadata = frontmatter.get("metadata")
        if metadata is None:
            metadata_map: dict[str, Any] = {}
        elif isinstance(metadata, Mapping):
            metadata_map = {str(key): value for key, value in metadata.items()}
        else:
            metadata_map = {}
            diagnostics.append(
                self._warning("invalid_metadata", "metadata should be a mapping", path)
            )

        allowed_tools = self._allowed_tools(frontmatter.get("allowed-tools"), path, diagnostics)
        extensions = {
            str(key): value for key, value in frontmatter.items() if key not in _STANDARD_FIELDS
        }
        skill = ParsedSkill(
            metadata=SkillMetadata(
                name=name,
                description=description,
                location=str(path),
                source=source,
                origin=origin,
                license=self._optional_text(frontmatter.get("license")),
                compatibility=compatibility,
                metadata=metadata_map,
                allowed_tools=allowed_tools,
                user_invocable=self._optional_bool(
                    frontmatter.get("user-invocable"),
                    default=True,
                ),
                disable_model_invocation=self._optional_bool(
                    frontmatter.get("disable-model-invocation"),
                    default=False,
                ),
                argument_hint=self._optional_text(frontmatter.get("argument-hint")),
                extensions=extensions,
            ),
            body=body.strip(),
            raw_content=raw,
        )
        return SkillParseResult(skill=skill, diagnostics=tuple(diagnostics))

    @staticmethod
    def _read_document(path: Path, *, metadata_only: bool) -> str:
        if not metadata_only:
            return path.read_text(encoding="utf-8-sig")
        with path.open(encoding="utf-8-sig") as stream:
            first = stream.readline()
            if not _FRONTMATTER_BOUNDARY.fullmatch(first.rstrip("\n")):
                return first
            lines = [first]
            for line in stream:
                lines.append(line)
                if _FRONTMATTER_BOUNDARY.fullmatch(line.rstrip("\n")):
                    break
        return "".join(lines)

    def _extract_frontmatter(self, raw: str) -> tuple[str, str] | None:
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.startswith("---"):
            return None
        boundaries = list(_FRONTMATTER_BOUNDARY.finditer(normalized))
        if len(boundaries) < 2 or boundaries[0].start() != 0:
            return None
        end = boundaries[1]
        return normalized[boundaries[0].end() : end.start()].strip("\n"), normalized[end.end() :]

    def _parse_yaml(
        self,
        text: str,
        path: Path,
    ) -> tuple[dict[str, Any] | None, list[SkillDiagnostic]]:
        try:
            loaded = yaml.load(text, Loader=_SAFE_LOADER)
        except yaml.YAMLError as exc:
            return None, [self._error("invalid_yaml", str(exc), path)]
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, Mapping):
            return None, [self._error("invalid_frontmatter", "frontmatter must be a mapping", path)]
        return {str(key): value for key, value in loaded.items()}, []

    def _name_diagnostics(
        self,
        name: str,
        parent_name: str,
        path: Path,
    ) -> list[SkillDiagnostic]:
        diagnostics: list[SkillDiagnostic] = []
        if name != parent_name:
            diagnostics.append(
                self._warning(
                    "name_directory_mismatch",
                    f"skill name {name!r} does not match directory {parent_name!r}",
                    path,
                )
            )
        if len(name) > 64:
            diagnostics.append(
                self._warning("name_too_long", "skill name exceeds 64 characters", path)
            )
        if not _VALID_NAME.fullmatch(name):
            diagnostics.append(
                self._warning(
                    "nonstandard_name",
                    "skill name is outside the lowercase alphanumeric-and-hyphen convention",
                    path,
                )
            )
        return diagnostics

    def _allowed_tools(
        self,
        value: object,
        path: Path,
        diagnostics: list[SkillDiagnostic],
    ) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip() or None
        diagnostics.append(
            self._warning("invalid_allowed_tools", "allowed-tools should be a string", path)
        )
        return None

    @staticmethod
    def _optional_text(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip() or None
        return None

    @staticmethod
    def _optional_bool(value: object, *, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        return default

    @staticmethod
    def _warning(code: str, message: str, path: Path) -> SkillDiagnostic:
        return SkillDiagnostic(code=code, message=message, path=str(path))

    @staticmethod
    def _error(code: str, message: str, path: Path) -> SkillDiagnostic:
        return SkillDiagnostic(level="error", code=code, message=message, path=str(path))

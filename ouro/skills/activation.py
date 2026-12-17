from __future__ import annotations

from collections.abc import Set
from pathlib import Path
from typing import TYPE_CHECKING

from ouro.kernel.errors import SkillActivationError
from ouro.serialization.input import InputContent, InputSkillReference
from ouro.skills import SkillCatalog, SkillDirectory, SkillMetadata, read_skill_activation

if TYPE_CHECKING:
    from ouro.serialization.messages import SkillActivationContent


def _selected_skill(
    catalog: SkillCatalog, request: InputSkillReference, *, disabled_scopes: Set[str] = frozenset()
) -> SkillMetadata:
    package = request.package
    if package is not None:
        target = f"{package.scope}/{package.folder}"
        matches = [entry for entry in catalog.skills if entry.identity == package]
    elif request.location is not None:
        target = request.location
        # A selected document can be reached through its package directory link.
        path = Path(target)
        matches = [
            entry
            for entry in catalog.skills
            if (document := Path(entry.location)) == path
            or (document.name == path.name and document.parent.resolve() / document.name == path)
        ]
    else:
        target = request.name
        matches = [entry for entry in catalog.skills if entry.name == target]

    if package is None and request.location is None:
        matches = [entry for entry in matches if entry.enabled] or matches
    if len(matches) > 1:
        sources = ", ".join(f"{entry.identity.scope}/{entry.identity.folder}" for entry in matches)
        raise SkillActivationError(
            "ambiguous_skill", request.name, f"ambiguous skill {target}: {sources}"
        )
    if not matches:
        for issue in catalog.diagnostics:
            if package is not None:
                relevant = issue.scope == package.scope and issue.folder in (None, package.folder)
            else:
                relevant = request.location is not None and Path(issue.path) == Path(
                    request.location
                )
            if relevant:
                raise SkillActivationError(
                    "ambiguous_skill"
                    if issue.code == "conflicting_package"
                    else "unloadable_skill",
                    request.name,
                    f"{target}: {issue.message} ({issue.path})",
                )
        if package is not None and package.scope in disabled_scopes:
            raise SkillActivationError(
                "disabled_skill", request.name, f"Skill source is disabled: {target}"
            )
        raise SkillActivationError("unknown_skill", request.name, f"Unknown skill: {target}")
    metadata = matches[0]
    if not metadata.enabled:
        raise SkillActivationError("disabled_skill", request.name, f"Skill is disabled: {target}")
    return metadata


def resolve_draft_skills(
    directory: SkillDirectory, workspace: str | None, draft: InputContent
) -> tuple[InputContent, list[str]]:
    _, catalog = directory.inspect(workspace, include_disabled=True)
    references = []
    problems = []
    for ref in draft.skills:
        if ref.package is None:
            try:
                entry = _selected_skill(catalog, ref)
            except SkillActivationError as exc:
                problems.append(str(exc))
            else:
                ref = ref.model_copy(update={"package": entry.identity, "location": None})
        references.append(ref)
    return draft.model_copy(update={"skills": tuple(references)}), problems


def resolve_user_activation(
    catalog: SkillCatalog, request: InputSkillReference, *, disabled_scopes: Set[str] = frozenset()
) -> SkillActivationContent:
    from ouro.serialization.messages import SkillActivationContent

    metadata = _selected_skill(catalog, request, disabled_scopes=disabled_scopes)
    try:
        name, instructions = read_skill_activation(metadata)
        return SkillActivationContent(
            name=name,
            original_selection=request if request.package is None or request.name != name else None,
            package=metadata.identity,
            text_offset=request.text_offset,
            order=request.order,
            source=metadata.source,
            location=metadata.location,
            base_directory=str(Path(metadata.location).parent),
            instructions=instructions,
        )
    except (OSError, ValueError) as exc:
        raise SkillActivationError(
            "unloadable_skill",
            request.name,
            f"Could not load skill {metadata.identity.scope}/{metadata.identity.folder}: {exc}",
        ) from exc

from __future__ import annotations

from collections.abc import Set
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ouro.kernel.errors import SkillActivationError
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.session import INPUT_REFERENCE_LIMIT, QueuedInput
from ouro.kernel.values import Json, JsonObject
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


def resolve_draft_skills(catalog: SkillCatalog, skills: list[Json]) -> JsonObject:
    references: list[Json] = []
    problems: list[Json] = []
    for item in skills:
        ref = InputSkillReference.model_validate(item)
        if ref.package is None:
            try:
                entry = _selected_skill(catalog, ref)
            except SkillActivationError as exc:
                problems.append(str(exc))
            else:
                ref = ref.model_copy(update={"package": entry.identity, "location": None})
        references.append(ref.model_dump(mode="json"))
    return {"skills": references, "problems": problems}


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


def activate_skills(
    directory: SkillDirectory,
    workspace: str | None,
    declared: tuple[SkillPackage, ...],
    item: QueuedInput,
) -> QueuedInput:
    """Resolve once at admission. Later runs replay the exact accepted instructions."""
    raw = item.payload["skills"]
    if item.source != "user" or not isinstance(raw, list) or len(raw) > INPUT_REFERENCE_LIMIT:
        raise ValueError(f"skills must be a list of up to {INPUT_REFERENCE_LIMIT} user references")
    if "content" in item.payload:
        raise ValueError("submit text and skill references without expanded content")
    if any(
        not isinstance(ref, dict)
        or ref.keys() - InputSkillReference.model_fields.keys()
        or not isinstance(ref.get("name"), str)
        or not str(ref["name"]).strip()
        or any(type(ref.get(k, 0)) is not int for k in ("order", "text_offset"))
        for ref in raw
    ):
        raise ValueError("invalid skill reference")
    draft = InputContent.model_validate({"text": item.payload.get("text", ""), "skills": raw})
    roots, catalog = directory.with_declarations(declared).inspect(workspace, include_disabled=True)
    disabled = {root.scope for root in roots if not root.enabled}
    content: list[Json] = [{"type": "text", "text": draft.text}] if draft.text else []
    refs: list[Json] = []
    seen = set()
    for ref in draft.skills:
        block = resolve_user_activation(catalog, ref, disabled_scopes=disabled)
        if block.package in seen:
            continue
        seen.add(block.package)
        refs.append(block.reference().model_dump(mode="json"))
        content.append(block.model_dump(mode="json"))
    return replace(item, payload=item.payload | {"skills": refs, "content": content})

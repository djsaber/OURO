from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from ouro.core.errors import SkillActivationError, SkillManagementError
from ouro.core.input_content import InputSkillReference
from ouro.core.messages import (
    MessageRecord,
    ModelMessage,
    SkillActivationContent,
)
from ouro.skills import SkillMetadata, read_skill_document
from ouro.skills.models import select_skill_by_name


def resolve_user_activation(
    by_location: Mapping[Path, SkillMetadata], request: InputSkillReference
) -> SkillActivationContent:
    if request.location is not None:
        metadata = by_location.get(Path(request.location))
    else:
        matches = [skill for skill in by_location.values() if skill.name == request.name]
        invocable = [skill for skill in matches if skill.user_invocation_error is None]
        try:
            metadata = (
                select_skill_by_name(invocable, request.name)
                if invocable
                else next(iter(matches), None)
            )
        except SkillManagementError as exc:
            raise SkillActivationError("ambiguous_skill", request.name, str(exc)) from exc
    if metadata is None:
        raise SkillActivationError(
            "unknown_skill",
            request.name,
            f"Unknown skill: {request.location or request.name}",
        )
    reason = metadata.user_invocation_error
    if reason is not None:
        detail = (
            "Skill is disabled"
            if reason == "disabled_skill"
            else "Skill does not allow explicit user invocation"
        )
        raise SkillActivationError(reason, request.name, f"{detail}: {request.name}")
    try:
        instructions = read_skill_document(metadata)
    except (OSError, ValueError) as exc:
        raise SkillActivationError(
            "unloadable_skill",
            request.name,
            f"Could not load skill {request.name}: {exc}",
        ) from exc
    return SkillActivationContent(
        name=metadata.name,
        text_offset=request.text_offset,
        order=request.order,
        source=metadata.source,
        location=metadata.location,
        base_directory=str(Path(metadata.location).parent),
        instructions=instructions,
    )


def compacted_skill_messages(
    messages: Sequence[MessageRecord],
) -> list[ModelMessage]:
    """Render the skill sources fixed by summary activation, without scanning history."""
    return [
        ModelMessage.text(
            role="user",
            text="".join(skill.render() for skill in message.skill_activations),
        )
        for message in messages
    ]

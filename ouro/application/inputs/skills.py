from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from ouro.core.errors import SkillActivationError, SkillManagementError
from ouro.core.input_content import InputSkillReference
from ouro.core.messages import (
    MessageRecord,
    ModelMessage,
    SkillActivationContent,
)
from ouro.skills import SkillMetadata, read_skill_document
from ouro.skills.models import select_skill_by_name, skills_by_location

type SkillCatalogResolver = Callable[[], tuple[SkillMetadata, ...]]


class SkillActivationService:
    """Resolve available documents and capture explicit selections as accepted user input."""

    def __init__(
        self,
        skills: tuple[SkillMetadata, ...] = (),
        resolver: SkillCatalogResolver | None = None,
    ) -> None:
        self.resolver = resolver
        self.skills = skills if resolver is None else ()

    def _by_location(self, contributions: Sequence[SkillMetadata]) -> dict[Path, SkillMetadata]:
        local = self.resolver() if self.resolver is not None else self.skills
        return skills_by_location((*local, *contributions))

    def available(self, contributions: Sequence[SkillMetadata]) -> tuple[SkillMetadata, ...]:
        entries = self._by_location(contributions).values()
        return tuple(sorted(entries, key=lambda entry: entry.name))

    def resolve_user_activation(
        self,
        contributions: Sequence[SkillMetadata],
        request: InputSkillReference,
    ) -> SkillActivationContent:
        return self.resolve_user_activations(contributions, (request,))[0]

    def resolve_user_activations(
        self,
        contributions: Sequence[SkillMetadata],
        requests: Sequence[InputSkillReference],
    ) -> tuple[SkillActivationContent, ...]:
        by_location = self._by_location(contributions)
        return tuple(self._load_activation(by_location, request) for request in requests)

    @staticmethod
    def _load_activation(
        by_location: Mapping[Path, SkillMetadata], request: InputSkillReference
    ) -> SkillActivationContent:
        if request.location is not None:
            metadata = by_location.get(Path(request.location))
        else:
            try:
                metadata = select_skill_by_name(by_location.values(), request.name)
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


__all__ = ["SkillActivationService", "SkillCatalogResolver", "compacted_skill_messages"]

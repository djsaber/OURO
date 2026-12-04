from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ouro.core.callbacks import run_blocking
from ouro.core.errors import SkillActivationError, SkillManagementError
from ouro.core.input_content import InputSkillReference
from ouro.core.messages import (
    MessageRecord,
    ModelMessage,
    SkillActivationContent,
)
from ouro.skills import SkillMetadata, load_skill_from_metadata
from ouro.skills.models import capture_skills, select_skill_by_name, skills_by_location

if TYPE_CHECKING:
    from ouro.application.runtime.extensions import RuntimeExtensions

type SkillCatalogResolver = Callable[[], tuple[SkillMetadata, ...]]


class SkillActivationService:
    """Publish directory metadata and capture selected documents as accepted user input."""

    def __init__(
        self,
        skills: tuple[SkillMetadata, ...] = (),
        resolver: SkillCatalogResolver | None = None,
    ) -> None:
        self.base_skills = capture_skills(skills)
        self.resolver = resolver
        self._refresh_lock = asyncio.Lock()

    async def refresh(
        self,
        extensions: RuntimeExtensions | None,
        skills: tuple[SkillMetadata, ...] | SkillCatalogResolver | None = None,
    ) -> None:
        source = self.resolver if skills is None else skills
        if source is None:
            return
        async with self._refresh_lock:
            entries = await run_blocking(source) if callable(source) else source
            captured = self.base_skills if entries == self.base_skills else capture_skills(entries)
            if extensions is not None:
                await extensions.replace_base_skills(captured)
            self.base_skills = captured

    def resolve_user_activation(
        self,
        skills: Sequence[SkillMetadata],
        request: InputSkillReference,
    ) -> SkillActivationContent:
        return self.resolve_user_activations(skills, (request,))[0]

    def resolve_user_activations(
        self,
        skills: Sequence[SkillMetadata],
        requests: Sequence[InputSkillReference],
    ) -> tuple[SkillActivationContent, ...]:
        by_location = skills_by_location(skills)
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
            loaded = load_skill_from_metadata(metadata, include_resources=False)
        except (OSError, ValueError) as exc:
            raise SkillActivationError(
                "unloadable_skill",
                request.name,
                f"Could not load skill {request.name}: {exc}",
            ) from exc
        return SkillActivationContent(
            name=loaded.metadata.name,
            text_offset=request.text_offset,
            order=request.order,
            source=loaded.metadata.source,
            location=loaded.metadata.location,
            base_directory=str(Path(loaded.metadata.location).parent),
            instructions=loaded.content,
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

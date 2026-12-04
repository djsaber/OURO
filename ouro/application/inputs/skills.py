from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ouro.core.callbacks import run_blocking
from ouro.core.errors import SkillActivationError
from ouro.core.input_content import InputSkillReference
from ouro.core.messages import (
    MessageRecord,
    ModelMessage,
    SkillActivationContent,
)
from ouro.skills import SkillMetadata, load_skill_from_metadata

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
        self.base_skills = tuple(item.model_copy(deep=True) for item in skills)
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
            if extensions is not None:
                await extensions.replace_base_skills(entries)
            if entries != self.base_skills:
                self.base_skills = tuple(item.model_copy(deep=True) for item in entries)

    def resolve_user_activation(
        self,
        skills: Sequence[SkillMetadata],
        request: InputSkillReference,
    ) -> SkillActivationContent:
        matches = [skill for skill in skills if skill.name == request.name]
        if not matches:
            raise SkillActivationError(
                "unknown_skill",
                request.name,
                f"Unknown skill: {request.name}",
            )
        if len(matches) > 1:
            raise RuntimeError(f"skill catalog contains duplicate name: {request.name}")
        metadata = matches[0]
        if not metadata.enabled:
            raise SkillActivationError(
                "disabled_skill",
                request.name,
                f"Skill is disabled: {request.name}",
            )
        if not metadata.user_invocable:
            raise SkillActivationError(
                "not_user_invocable",
                request.name,
                f"Skill does not allow explicit user invocation: {request.name}",
            )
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

    def resolve_user_activations(
        self,
        skills: Sequence[SkillMetadata],
        requests: Sequence[InputSkillReference],
    ) -> tuple[SkillActivationContent, ...]:
        return tuple(self.resolve_user_activation(skills, request) for request in requests)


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

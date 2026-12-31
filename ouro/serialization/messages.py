"""Durable skill activation content for session input."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from ouro.kernel.provider_input import render_skill
from ouro.kernel.skill import SkillPackageId
from ouro.serialization import OuroModel
from ouro.serialization.input import InputSkillReference

SkillActivationSource = Literal["user", "workspace", "plugin"]


class SkillActivationContent(OuroModel):
    """Durable user-selected skill instructions before Provider projection."""

    type: Literal["skill_activation"] = "skill_activation"
    package: SkillPackageId | None = None
    original_selection: InputSkillReference | None = None
    name: str = Field(min_length=1)
    text_offset: int = Field(default=0, ge=0)
    order: int = Field(default=0, ge=0)
    source: SkillActivationSource
    location: str = Field(min_length=1)
    base_directory: str = Field(min_length=1)
    instructions: str = Field(min_length=1)

    @field_validator("name", "location", "base_directory", "instructions")
    @classmethod
    def require_non_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("skill activation fields must not be blank")
        return value

    def reference(self) -> InputSkillReference:
        return InputSkillReference(
            name=self.original_selection.name if self.original_selection else self.name,
            package=self.package,
            location=self.location if self.package is None else None,
            text_offset=self.text_offset,
            order=self.order,
        )

    def render(self) -> str:
        return render_skill(
            self.name, self.source, self.location, self.base_directory, self.instructions
        )

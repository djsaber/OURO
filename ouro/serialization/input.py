"""User-authored text, file, skill and session references in one submission."""

from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from ouro.kernel.skill import SkillPackageId
from ouro.serialization import ApplicationDTO, OuroModel


class InputElement(OuroModel):
    text_offset: int = Field(default=0, ge=0)
    order: int = Field(default=0, ge=0)


class InputFileItem(InputElement):
    name: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value.strip() or any(char in value for char in "/\\\r\n\t\x00"):
            raise ValueError("attachment name must be a single file name")
        return value


class InputAttachment(InputFileItem):
    kind: Literal["upload"] = "upload"
    resource_id: str = Field(min_length=1)

    @property
    def label(self) -> str:
        return self.name


class InputFileReference(InputFileItem):
    kind: Literal["reference"] = "reference"
    path: str = Field(min_length=1)
    workspace: str | None = None

    @field_validator("path", "workspace")
    @classmethod
    def validate_path(cls, value: str | None) -> str | None:
        if value is not None and (
            any(char in value for char in "\r\n\x00")
            or not (PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute())
        ):
            raise ValueError("file reference requires an absolute path")
        return value

    @property
    def label(self) -> str:
        return "@" + self.name


InputFile = Annotated[InputAttachment | InputFileReference, Field(discriminator="kind")]


class InputSkillReference(InputElement):
    name: str = Field(min_length=1)
    package: SkillPackageId | None = None
    location: str | None = Field(default=None, min_length=1)

    @property
    def identity(self) -> SkillPackageId | Path | str:
        if self.package is not None:
            return self.package
        return Path(self.location) if self.location is not None else self.name

    @property
    def label(self) -> str:
        return "@" + self.name


class InputSessionReference(InputElement):
    session_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=160)

    @property
    def name(self) -> str:
        return self.title

    @property
    def label(self) -> str:
        return "@" + self.title


type InputItem = InputFile | InputSkillReference | InputSessionReference


class InputContent(OuroModel):
    text: str = ""
    attachments: tuple[InputFile, ...] = ()
    skills: tuple[InputSkillReference, ...] = ()
    sessions: tuple[InputSessionReference, ...] = ()

    @model_validator(mode="after")
    def validate_positions(self) -> Self:
        text_length = len(self.text)
        for kind, items in (
            ("attachment", self.attachments),
            ("skill", self.skills),
            ("session", self.sessions),
        ):
            previous = 0
            for item in items:
                if not previous <= item.text_offset <= text_length:
                    raise ValueError(f"{kind} positions must be ordered within the input text")
                previous = item.text_offset
        return self

    @property
    def elements(self) -> tuple[InputItem, ...]:
        return tuple(
            sorted(
                (*self.attachments, *self.skills, *self.sessions),
                key=lambda item: (item.text_offset, item.order),
            )
        )

    @classmethod
    def from_elements(cls, text: str, elements: tuple[InputItem, ...]) -> InputContent:
        """Capture display order when references share a text position."""
        if any(isinstance(item, InputSkillReference | InputSessionReference) for item in elements):
            elements = tuple(
                item.model_copy(update={"order": order}) for order, item in enumerate(elements)
            )
        return cls(
            text=text,
            attachments=tuple(item for item in elements if isinstance(item, InputFileItem)),
            sessions=tuple(item for item in elements if isinstance(item, InputSessionReference)),
            skills=tuple(item for item in elements if isinstance(item, InputSkillReference)),
        )

    @property
    def resource_refs(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                item.resource_id for item in self.attachments if isinstance(item, InputAttachment)
            )
        )

    @property
    def is_empty(self) -> bool:
        return (
            not self.text.strip() and not self.attachments and not self.skills and not self.sessions
        )

    def followed_by(self, other: InputContent) -> InputContent:
        """Preserve both drafts when restoring an input into an occupied composer."""
        if self.is_empty:
            return other
        if other.is_empty:
            return self
        prefix = self.text + "\n"
        existing_sessions = {s.session_id for s in self.sessions}
        existing_skills = {item.identity for item in self.skills}
        return InputContent(
            text=prefix + other.text,
            attachments=(
                *self.attachments,
                *(
                    item.model_copy(update={"text_offset": len(prefix) + item.text_offset})
                    for item in other.attachments
                ),
            ),
            sessions=(
                *self.sessions,
                *(
                    item.model_copy(update={"text_offset": len(prefix) + item.text_offset})
                    for item in other.sessions
                    if item.session_id not in existing_sessions
                ),
            ),
            skills=(
                *self.skills,
                *(
                    item.model_copy(update={"text_offset": len(prefix) + item.text_offset})
                    for item in other.skills
                    if item.identity not in existing_skills
                ),
            ),
        )


class UserMessageEdit(ApplicationDTO):
    """A selected input and the extent of the history the user agreed to replace."""

    message_id: str
    history_epoch: int = Field(ge=0)
    message_count: int = Field(ge=1)

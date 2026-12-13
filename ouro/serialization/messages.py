"""Message values accepted by a wire provider."""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import Field, JsonValue, field_validator, model_validator

from ouro.kernel.content import MediaContent, TextContent
from ouro.kernel.message import MessageRole
from ouro.kernel.skill import SkillPackageId
from ouro.kernel.values import new_id
from ouro.serialization import OuroModel
from ouro.serialization.input import InputSkillReference
from ouro.serialization.semantics import (
    MessageSemantics,
    SemanticAttributes,
    SemanticTag,
    escape_semantic_envelope_delimiters,
    render_semantic_envelope,
)


class ToolCallRequest(OuroModel):
    id: str = Field(default_factory=lambda: new_id("tool"))
    name: str
    arguments: JsonValue = Field(default_factory=dict)
    source_index: int = Field(default=0, ge=0)

    @property
    def named_arguments(self) -> dict[str, JsonValue]:
        return self.arguments if isinstance(self.arguments, dict) else {}

    @property
    def tool_call_id(self) -> str:
        return self.id

    @property
    def tool_name(self) -> str:
        return self.name


class ToolCallProducer(OuroModel):
    kind: Literal["model", "driver"] = "model"
    driver_id: str | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if (self.kind == "driver") != bool(self.driver_id):
            raise ValueError("only Driver tool calls require a Driver identity")
        return self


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
        attributes = {
            "name": self.name,
            "source": self.source,
            "location": self.location,
            "base-directory": self.base_directory,
        }
        instructions = render_semantic_envelope(
            self.instructions, "ouro-skill-activation", attributes
        )
        return (
            "The user explicitly activated this skill. Follow its instructions for this "
            "request.\n\n"
            f"{instructions}\n\n"
        )


ContentBlock = Annotated[
    TextContent | MediaContent | SkillActivationContent,
    Field(discriminator="type"),
]


class ToolResultReference(OuroModel):
    tool_call_id: str
    tool_name: str
    is_error: bool = False
    producer: ToolCallProducer = Field(default_factory=ToolCallProducer)


class ProviderContinuationArtifact(OuroModel):
    """Protocol replay data, separate from canonical conversation facts.

    Core persists opaque blocks; the target codec decides replay compatibility.
    Incompatible routes continue from canonical content and complete tool frames.
    Retained response data is independent of its Run's execution authority.
    """

    provider_id: str
    protocol: str
    model_id: str
    blocks: tuple[dict[str, Any], ...]

    @model_validator(mode="after")
    def _validate_identity_and_blocks(self) -> ProviderContinuationArtifact:
        if not self.provider_id.strip() or not self.protocol.strip() or not self.model_id.strip():
            raise ValueError("provider continuation identity must not be empty")
        if not self.blocks:
            raise ValueError("provider continuation must contain at least one opaque block")
        return self

    def matches(self, *, provider_id: str, protocol: str, model_id: str) -> bool:
        return (
            self.provider_id == provider_id
            and self.protocol == protocol
            and self.model_id == model_id
        )


class ModelMessage(MessageSemantics):
    """Provider-neutral message containing only model-visible semantics.

    Canonical ``MessageRecord`` identity, persistence metadata and resource
    references deliberately stop at the context projection boundary.
    """

    role: MessageRole
    content: list[ContentBlock] = Field(default_factory=list)
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    tool_result: ToolResultReference | None = None
    reasoning_content: str = ""
    provider_continuation: ProviderContinuationArtifact | None = None

    @model_validator(mode="after")
    def validate_tool_fields(self) -> ModelMessage:
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only assistant model messages may contain tool_calls")
        if self.tool_result is not None and self.role != "tool_result":
            raise ValueError("only tool_result model messages may contain tool_result")
        if (self.reasoning_content or self.provider_continuation is not None) and (
            self.role != "assistant"
        ):
            raise ValueError("only assistant model messages may contain reasoning state")
        _validate_skill_activation_blocks(self.role, self.content)
        return self

    @classmethod
    def from_record(cls, message: object) -> ModelMessage:
        return cls.model_validate(message, from_attributes=True)

    @classmethod
    def text(
        cls,
        *,
        role: MessageRole,
        text: str,
        semantic_tag: SemanticTag | None = None,
        semantic_attributes: SemanticAttributes | None = None,
    ) -> ModelMessage:
        return cls(
            role=role,
            content=[TextContent(text=text)],
            semantic_tag=semantic_tag,
            semantic_attributes=semantic_attributes or {},
        )

    @property
    def text_content(self) -> str:
        return "".join(block.text for block in self.content if isinstance(block, TextContent))


def model_visible_message(
    message: ModelMessage, *, supports_inline_system_messages: bool = False
) -> ModelMessage:
    """Project one canonical message into the exact semantics sent to a model."""

    model_message = message
    role = model_message.role
    if role == "harness":
        role = "system" if supports_inline_system_messages else "user"
    tag = model_message.semantic_tag
    if tag is None and not any(
        isinstance(block, SkillActivationContent) for block in model_message.content
    ):
        return (
            model_message
            if role == model_message.role
            else model_message.model_copy(update={"role": role})
        )
    content = [
        TextContent(text=block.render()) if isinstance(block, SkillActivationContent) else block
        for block in model_message.content
    ]
    if tag is None:
        return model_message.model_copy(update={"role": role, "content": content})
    for index, block in enumerate(content):
        if isinstance(block, TextContent):
            escaped = escape_semantic_envelope_delimiters(block.text, tag)
            if escaped != block.text:
                content[index] = TextContent(text=escaped)
    return model_message.model_copy(
        update={
            "role": role,
            "content": [
                TextContent(text=f"{model_message.opening_tag()}\n"),
                *content,
                TextContent(text=f"\n</{tag}>"),
            ],
            "semantic_tag": None,
            "semantic_attributes": {},
        }
    )


def model_visible_messages(
    message: ModelMessage, *, supports_inline_system_messages: bool
) -> tuple[ModelMessage, ...]:
    """Present harness text at the declared role and its media in native user content."""
    visible = model_visible_message(
        message, supports_inline_system_messages=supports_inline_system_messages
    )
    if message.role == "harness" and supports_inline_system_messages:
        media: list[ContentBlock] = [
            block for block in visible.content if isinstance(block, MediaContent)
        ]
        if media:
            attachment = ModelMessage(role="user", content=media)
            text = [block for block in visible.content if not isinstance(block, MediaContent)]
            if text:
                return attachment, visible.model_copy(update={"content": text})
            return (attachment,)
    return (visible,)


def _validate_skill_activation_blocks(role: MessageRole, content: list[ContentBlock]) -> None:
    if role != "user" and any(isinstance(block, SkillActivationContent) for block in content):
        raise ValueError("skill activation content is only valid on user messages")

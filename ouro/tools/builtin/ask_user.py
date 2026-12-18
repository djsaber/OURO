"""AskUser validation, request construction and host-facing wire records."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, field_validator, model_validator

from ouro.prompts import AFK_CONTEXT_PROMPT
from ouro.serialization import OuroModel
from ouro.tools.base import (
    Tool,
    ToolDefinition,
    ToolExecutionContext,
    ToolInputRequest,
    ToolInvocation,
)
from ouro.tools.builtin.common import result_schema, tool_parameters

ASK_USER_TOOL_NAME = "AskUser"


ASK_USER_REQUEST_TYPE = "ask_user"


class AskUserOption(OuroModel):
    label: str = Field(
        min_length=1,
        description="Short, distinct choice.",
    )
    description: str = Field(
        min_length=1,
        description="Explain the consequence of this choice.",
    )

    @field_validator("label", "description")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("text must not be blank")
        return normalized


class AskUserQuestion(OuroModel):
    id: str = Field(
        min_length=1,
        max_length=32,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Unique snake_case ID.",
    )
    header: str = Field(
        min_length=1,
        max_length=12,
        description="Short topic label.",
    )
    question: str = Field(
        min_length=1,
        description="Self-contained question.",
    )
    options: tuple[AskUserOption, ...] = Field(
        min_length=2,
        max_length=4,
        description="Distinct choices. Free text is built in, so omit 'Other'.",
    )
    multi_select: bool = Field(
        default=False,
        description="Allow several answers when the choices can apply together.",
    )

    @field_validator("header", "question")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("text must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_distinct_options(self) -> Self:
        labels = [option.label.casefold() for option in self.options]
        if len(labels) != len(set(labels)):
            raise ValueError("option labels must be unique within a question")
        return self


class AskUserArguments(OuroModel):
    questions: tuple[AskUserQuestion, ...] = Field(
        min_length=1,
        max_length=3,
        description="Related decisions for the user.",
    )

    @model_validator(mode="after")
    def validate_distinct_question_ids(self) -> Self:
        ids = [question.id for question in self.questions]
        if len(ids) != len(set(ids)):
            raise ValueError("question ids must be unique")
        return self


class AskUserRequest(AskUserArguments):
    type: Literal["ask_user"] = "ask_user"

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


NonEmptyAnswers = Annotated[list[str], Field(min_length=1)]


class AskUserAnswer(OuroModel):
    answers: dict[str, NonEmptyAnswers]

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


def parse_builtin_ask_user_request(
    tool_name: str,
    data: object,
) -> AskUserRequest | None:
    """Parse only the Host request emitted by OURO's built-in AskUser tool."""

    if (
        tool_name != ASK_USER_TOOL_NAME
        or not isinstance(data, dict)
        or data.get("type") != ASK_USER_REQUEST_TYPE
    ):
        return None
    return AskUserRequest.model_validate(data)


_ASK_USER_DESCRIPTION = (
    "Ask the user to resolve a consequential choice that context cannot answer. "
    "Execution waits for a reply in interactive sessions."
)


def builtin_ask_user_tool() -> Tool:
    return Tool(
        definition=ToolDefinition(
            name=ASK_USER_TOOL_NAME,
            description=_ASK_USER_DESCRIPTION,
            parameters_schema=tool_parameters(AskUserArguments),
            result_schema=result_schema(answer={}),
            permission_mode="auto",
            effect="read_only",
            ptc_by_default=False,
        ),
        handler=_ask_user,
        unattended_reply=AFK_CONTEXT_PROMPT,
    )


def _ask_user(invocation: ToolInvocation, context: ToolExecutionContext) -> ToolInputRequest:
    arguments = AskUserArguments.model_validate(invocation.arguments)
    request = AskUserRequest(questions=arguments.questions)
    return ToolInputRequest(data=request.to_json())


__all__ = [
    "ASK_USER_REQUEST_TYPE",
    "ASK_USER_TOOL_NAME",
    "AskUserAnswer",
    "AskUserArguments",
    "AskUserOption",
    "AskUserQuestion",
    "AskUserRequest",
    "builtin_ask_user_tool",
    "parse_builtin_ask_user_request",
]

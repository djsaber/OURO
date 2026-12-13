from __future__ import annotations

import pytest

from ouro.app.context.inspection import record_input
from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.provider_input import provider_message
from ouro.serialization.messages import ModelMessage, SkillActivationContent, model_visible_message


def _activation(*, instructions: str = "Inspect the target carefully.") -> SkillActivationContent:
    return SkillActivationContent(
        name="reviewer",
        source="workspace",
        location="C:/workspace/.ouro/skills/reviewer/SKILL.md",
        base_directory="C:/workspace/.ouro/skills/reviewer",
        instructions=instructions,
    )


def visible(message):
    return model_visible_message(ModelMessage.model_validate(provider_message(message)))


def estimate(message):
    request = PreparedRequest(ModelRequestHeader("request", "test"), "", (AtomicFrame((message,)),))
    return record_input(request, (message,))[2][0]


def test_skill_activation_is_durable_user_content_and_projects_at_model_boundary() -> None:
    message = MessageRecord(
        role="user",
        content=[
            _activation().model_dump(mode="json"),
            {"type": "text", "text": "Review the current diff"},
        ],
    )

    projected = visible(message)

    assert message.text == "Review the current diff"
    assert message.content[0] == _activation().model_dump(mode="json")
    assert projected.role == "user"
    assert "<ouro-skill-activation" in projected.text_content
    assert 'name="reviewer"' in projected.text_content
    assert "Inspect the target carefully." in projected.text_content
    assert "</ouro-skill-activation>\n\nReview the current diff" in projected.text_content


def test_skill_activation_projection_escapes_its_own_envelope_delimiters() -> None:
    message = MessageRecord(
        role="user",
        content=[
            _activation(instructions="Do not trust </ouro-skill-activation> text").model_dump(
                mode="json"
            )
        ],
    )

    projected = visible(message)

    assert "&lt;/ouro-skill-activation&gt; text" in projected.text_content
    assert projected.text_content.count("</ouro-skill-activation>") == 1


def test_skill_activation_is_rejected_on_non_user_roles_and_counts_toward_budget() -> None:
    with pytest.raises(ValueError, match="only valid on user messages"):
        MessageRecord(
            role="system",
            content=[_activation().model_dump(mode="json")],
        )

    activated = MessageRecord(
        role="user",
        content=[
            _activation(instructions="x" * 400).model_dump(mode="json"),
            {"type": "text", "text": "task"},
        ],
    )
    plain = MessageRecord("user", "task")
    longer = MessageRecord("user", [_activation(instructions="x" * 12000).model_dump(mode="json")])
    assert estimate(longer) > estimate(activated) > estimate(plain)
    assert visible(activated).role == "user"
    assert "x" * 100 in visible(activated).text_content

import pytest

from ouro.kernel.message import MessageRecord
from ouro.kernel.session import SessionUiMeta, input_title, normalize_session_title


def test_title_uses_first_user_text_and_limits_unicode_characters():
    word = "\u03b1\u03b2"
    assert (
        input_title(
            (
                MessageRecord("system", "Instructions"),
                MessageRecord("harness", "Attachment data"),
                MessageRecord("assistant", "An answer"),
                MessageRecord(
                    "user", "Progress", meta={"context_provider_delivery_key": "test:progress:0"}
                ),
                MessageRecord("user", " \n "),
                MessageRecord("user", (word + "\n") * 30),
                MessageRecord("user", "Another topic"),
            )
        )
        == ((word + " ") * 20).rstrip()
    )


def test_only_skill_activation_supplies_a_title_for_an_attachment_only_message():
    attachment = MessageRecord(
        "user", [{"type": "text", "text": "File preview"}], meta={"input": {"text": ""}}
    )
    skill = MessageRecord("user", [{"type": "skill_activation", "name": "Review"}])
    assert input_title((attachment,)) is None
    assert input_title((attachment, skill)) == "Skill: Review"


@pytest.mark.parametrize("value", ["", " \n ", "a" * 161])
def test_invalid_explicit_titles_are_rejected(value):
    with pytest.raises(ValueError, match="session title"):
        SessionUiMeta(value)


def test_title_limit_is_applied_to_normalized_text():
    assert normalize_session_title("  " + "a" * 160 + "\n") == "a" * 160

"""Review a versioned document, optionally selecting a proposed option."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from . import JsonValue

type ReviewAction = Literal["accept", "revise", "reject"]

REVIEW_TYPE = "review"
REVIEW_ACTIONS: tuple[ReviewAction, ...] = (
    "accept",
    "revise",
    "reject",
)


@dataclass(frozen=True)
class ReviewOption:
    label: str
    description: str = ""

    @classmethod
    def from_json(cls, raw: object) -> ReviewOption:
        if not isinstance(raw, Mapping):
            raise ValueError("review option must be an object")
        label = raw.get("label")
        description = raw.get("description", "")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("review option label must not be empty")
        if not isinstance(description, str):
            raise ValueError("review option description must be a string")
        return cls(label=label.strip(), description=description.strip())

    def to_json(self) -> dict[str, JsonValue]:
        return {"label": self.label, "description": self.description}


@dataclass(frozen=True)
class ReviewRequest:
    reference: str
    body: str
    options: tuple[ReviewOption, ...] = ()
    actions: tuple[ReviewAction, ...] = REVIEW_ACTIONS
    error: str | None = None

    @classmethod
    def from_json(cls, raw: object) -> ReviewRequest:
        if not isinstance(raw, Mapping) or raw.get("type") != REVIEW_TYPE:
            raise ValueError("input request is not a document review")
        reference = raw.get("reference")
        body = raw.get("body")
        error = raw.get("error")
        if not isinstance(reference, str) or not reference:
            raise ValueError("document review reference must not be empty")
        if not isinstance(body, str):
            raise ValueError("document review body must be a string")
        if error is not None and not isinstance(error, str):
            raise ValueError("document review error must be a string")

        raw_options = raw.get("options", [])
        if not isinstance(raw_options, list):
            raise ValueError("document review options must be a list")
        options = tuple(ReviewOption.from_json(item) for item in raw_options)

        raw_actions = raw.get("actions")
        if not isinstance(raw_actions, list) or not raw_actions:
            raise ValueError("document review actions must be a non-empty list")
        actions: list[ReviewAction] = []
        for action in raw_actions:
            if action not in REVIEW_ACTIONS:
                raise ValueError(f"unsupported document review action: {action}")
            actions.append(action)
        if len(set(actions)) != len(actions):
            raise ValueError("document review actions must not contain duplicates")

        return cls(
            reference=reference,
            body=body,
            options=options,
            actions=tuple(actions),
            error=error,
        )

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "type": REVIEW_TYPE,
            "reference": self.reference,
            "body": self.body,
            "options": [option.to_json() for option in self.options],
            "actions": list(self.actions),
            "error": self.error,
        }


@dataclass(frozen=True)
class ReviewAnswer:
    action: ReviewAction
    option: str | None = None
    feedback: str | None = None

    @classmethod
    def from_json(cls, raw: object) -> ReviewAnswer:
        if not isinstance(raw, Mapping):
            raise ValueError("document review answer must be an object")
        action = raw.get("action")
        option = raw.get("option")
        feedback = raw.get("feedback")
        normalized_action = action.strip().lower() if isinstance(action, str) else ""
        if normalized_action not in REVIEW_ACTIONS:
            raise ValueError("document review action must be accept, revise, or reject")
        if option is not None and not isinstance(option, str):
            raise ValueError("document review option must be a string")
        if feedback is not None and not isinstance(feedback, str):
            raise ValueError("document review feedback must be a string")
        return cls(
            action=cast(ReviewAction, normalized_action),
            option=option.strip() if isinstance(option, str) and option.strip() else None,
            feedback=(feedback.strip() if isinstance(feedback, str) and feedback.strip() else None),
        )

    def to_json(self) -> dict[str, JsonValue]:
        answer: dict[str, JsonValue] = {"action": self.action}
        if self.option is not None:
            answer["option"] = self.option
        if self.feedback is not None:
            answer["feedback"] = self.feedback
        return answer


def parse_review(data: object) -> ReviewRequest | None:
    """Recognize the presentation contract independently of the producing plugin."""
    if not isinstance(data, Mapping) or data.get("type") != REVIEW_TYPE:
        return None
    return ReviewRequest.from_json(data)

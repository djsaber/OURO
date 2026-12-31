"""Plugin-defined decisions on displayed content. Field-based questions use AskUser."""

from dataclasses import asdict, dataclass

from . import JsonValue


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected non-empty review text")
    return value.strip()


@dataclass(frozen=True, slots=True)
class ReviewOption:
    label: str
    description: str = ""

    def __post_init__(self) -> None:
        _text(self.label)
        if not isinstance(self.description, str):
            raise ValueError("Invalid option description")


@dataclass(frozen=True, slots=True)
class ReviewAction:
    key: str
    label: str
    description: str = ""
    options: tuple[ReviewOption, ...] = ()
    prompt: str = ""
    feedback: bool = False

    def __post_init__(self) -> None:
        _text(self.key)
        _text(self.label)
        if (
            not isinstance(self.description, str)
            or not isinstance(self.prompt, str)
            or type(self.feedback) is not bool
        ):
            raise ValueError("Invalid review action")
        if self.feedback and self.options:
            raise ValueError("An action can collect either feedback or an option")
        if len({_text(o.label) for o in self.options}) != len(self.options):
            raise ValueError("Duplicate review option")


@dataclass(frozen=True, slots=True)
class ReviewAnswer:
    action: str
    option: str | None = None
    feedback: str | None = None

    def to_json(self) -> dict[str, JsonValue]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    title: str
    body: str
    actions: tuple[ReviewAction, ...]
    prompt: str = "Choose an action"
    error: str | None = None

    def __post_init__(self) -> None:
        _text(self.title)
        _text(self.prompt)
        if (
            not isinstance(self.body, str)
            or self.error is not None
            and not isinstance(self.error, str)
        ):
            raise ValueError("Invalid review content")
        if not self.actions or len({a.key for a in self.actions}) != len(self.actions):
            raise ValueError("Provide distinct review actions")

    @classmethod
    def from_json(cls, raw: object) -> ReviewRequest:
        if not isinstance(raw, dict) or raw.get("type") != "review":
            raise ValueError("Expected a review")
        data = raw.copy()
        del data["type"]
        actions = []
        try:
            items = data.pop("actions")
            if not isinstance(items, list):
                raise ValueError("Expected an action list")
            for action in items:
                if not isinstance(action, dict):
                    raise ValueError("Expected an action object")
                fields = action.copy()
                raw_options = fields.pop("options", [])
                if not isinstance(raw_options, list):
                    raise ValueError("Expected an option list")
                options = tuple(ReviewOption(**item) for item in raw_options)
                actions.append(ReviewAction(**fields, options=options))
            return cls(**data, actions=tuple(actions))
        except (KeyError, TypeError) as exc:
            raise ValueError("Invalid review request") from exc

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "type": "review",
            "title": self.title,
            "body": self.body,
            "prompt": self.prompt,
            "error": self.error,
            "actions": [
                asdict(a) | {"options": [asdict(o) for o in a.options]} for a in self.actions
            ],
        }

    def answer(self, raw: object) -> ReviewAnswer:
        """Validate a submitted decision against the exact choices offered."""
        if not isinstance(raw, dict) or raw.keys() - {"action", "feedback", "option"}:
            raise ValueError("Invalid review answer")
        action = next((a for a in self.actions if a.key == raw.get("action")), None)
        if action is None:
            raise ValueError("Select an available action")
        option = raw.get("option")
        if action.options:
            if option not in tuple(o.label for o in action.options):
                raise ValueError("Select an available option")
        elif option is not None:
            raise ValueError("This action has no options")
        if not action.feedback and "feedback" in raw:
            raise ValueError("This action takes no feedback")
        return ReviewAnswer(
            action.key, option, _text(raw.get("feedback")) if action.feedback else None
        )

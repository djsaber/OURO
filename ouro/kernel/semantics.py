from __future__ import annotations

import re
from dataclasses import dataclass, field
from xml.sax.saxutils import quoteattr

_RESERVED_SEMANTIC_TAGS = frozenset(
    {
        "assistant",
        "developer",
        "system",
        "tool",
        "tool-result",
        "user",
    }
)


def validate_semantic_tag(value: str) -> str:
    if not 1 <= len(value) <= 64:
        raise ValueError("semantic tag length must be between 1 and 64 characters")
    if re.fullmatch(r"[a-z][a-z0-9-]*", value) is None:
        raise ValueError(
            "semantic tag must start with a lowercase letter and contain only "
            "lowercase letters, digits, or hyphens"
        )
    if value in _RESERVED_SEMANTIC_TAGS:
        raise ValueError(f"semantic tag {value!r} is reserved for a model role")
    return value


def escape_semantic_envelope_delimiters(text: str, semantic_tag: str) -> str:
    """Escape only delimiters that could alter the declared semantic envelope."""

    tag = validate_semantic_tag(semantic_tag)
    return _escape_semantic_envelope_delimiters(text, tag)


def _escape_semantic_envelope_delimiters(text: str, tag: str) -> str:
    pattern = re.compile(
        rf"<\s*/?\s*{re.escape(tag)}(?:\s+[^<>]*?)?\s*/?\s*>",
        re.IGNORECASE,
    )
    return pattern.sub(
        lambda match: match.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageSemantics:
    semantic_tag: str | None = None
    semantic_attributes: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.semantic_tag is not None:
            validate_semantic_tag(self.semantic_tag)
        if any(not re.fullmatch(r"[a-z][a-z0-9_-]*", k) for k in self.semantic_attributes):
            raise ValueError("invalid semantic attribute name")
        if self.semantic_attributes and self.semantic_tag is None:
            raise ValueError("semantic attributes require a semantic tag")

    def opening_tag(self) -> str:
        assert self.semantic_tag is not None
        fields = "".join(
            f" {key}={quoteattr(value)}" for key, value in self.semantic_attributes.items()
        )
        return f"<{self.semantic_tag}{fields}>"


def render_semantic_envelope(
    text: str, semantic_tag: str, attributes: dict[str, str] | None = None
) -> str:
    """Project raw provider-owned text through one validated semantic envelope."""
    semantics = MessageSemantics(semantic_tag=semantic_tag, semantic_attributes=attributes or {})
    escaped = _escape_semantic_envelope_delimiters(text, semantic_tag)
    return f"{semantics.opening_tag()}\n{escaped}\n</{semantic_tag}>"

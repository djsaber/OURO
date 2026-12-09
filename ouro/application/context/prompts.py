"""System prompt sources resolved at a request preparation boundary."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from ouro.core.base import Metadata


@dataclass(frozen=True)
class PromptContext:
    system_prompt: str
    source: Literal["static", "default", "replacement", "override"] = "static"
    revision: int | None = None
    replacement_id: str | None = None
    addition_ids: tuple[str, ...] = ()
    fragments: tuple[str, ...] = ()

    def with_run_instructions(self, skills: str, agent: str) -> PromptContext:
        fragments = tuple(text.strip() for text in (skills, agent) if text.strip())
        return replace(self, fragments=(*fragments, *self.fragments))

    def metadata(self) -> Metadata:
        return {
            "source": self.source,
            "revision": self.revision,
            "replacement_id": self.replacement_id,
            "addition_ids": list(self.addition_ids),
        }


PromptContextResolver = Callable[[], PromptContext]

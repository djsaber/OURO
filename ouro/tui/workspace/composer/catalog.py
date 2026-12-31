from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ouro.tui.runtime.state import SessionCapability
    from ouro.tui.ui.menu_parts import MenuDestination


@dataclass(frozen=True, slots=True)
class TuiCommand:
    name: str
    title: str
    description: str
    argument_hint: str | None = None
    aliases: tuple[str, ...] = ()
    argument_options: tuple[TuiCommandArgument, ...] = ()
    freeform_arguments: bool = False
    capability: SessionCapability = "submit"
    destination: MenuDestination | None = None
    menu: tuple[str, str] | None = None
    standalone: str | None = None
    needs_history: bool = False
    restore_on_switch: bool = False
    refresh_models: bool = False
    presence_toggle: bool = False
    execute_on_select: bool = False

    @property
    def usage(self) -> str:
        return f"{self.name} {self.argument_hint}" if self.argument_hint else self.name

    @property
    def input_hint(self) -> str | None:
        """Return syntax that is not already represented by the argument menu."""

        if not self.argument_hint:
            return None
        option_values = {
            option.value.casefold() for option in self.argument_options if option.value
        }
        if not option_values:
            return _input_format(self.argument_hint)

        remaining: list[str] = []
        for branch in _split_usage_branches(self.argument_hint):
            bracket_choices = _bracket_choices(branch)
            if bracket_choices is not None:
                choices = [
                    choice for choice in bracket_choices if choice.casefold() not in option_values
                ]
                if choices:
                    remaining.append("[" + "|".join(choices) + "]")
                continue
            head, _separator, _tail = branch.partition(" ")
            if head.casefold() not in option_values:
                remaining.append(branch)
        return _input_format(" | ".join(remaining)) or None

    @property
    def takes_arguments(self) -> bool:
        return self.argument_hint is not None or bool(self.argument_options)

    def matches(self, query: str) -> bool:
        needle = query.casefold().strip()
        values = (self.name, *self.aliases)
        return any(value.casefold().startswith(needle) for value in values)

    def accepts_argument(self, argument: str) -> bool:
        if not argument.strip():
            return True
        return self.takes_arguments and (
            self.freeform_arguments
            or any(option.is_suggestion for option in self.argument_options)
            or bool(matching_arguments(self, argument))
        )


@dataclass(frozen=True, slots=True)
class TuiCommandArgument:
    value: str
    description: str
    argument_hint: str | None = None
    label: str | None = None
    accent: str | None = None
    trailing: str = ""
    trailing_badge: str = ""
    checked: bool | None = None
    is_suggestion: bool = False

    @property
    def display_label(self) -> str:
        return self.label or self.value

    @property
    def usage(self) -> str:
        return f"{self.value} {self.argument_hint}" if self.argument_hint else self.value

    @property
    def input_hint(self) -> str:
        """Return the argument suffix in directly insertable form."""

        return _input_format(self.argument_hint)

    @property
    def requires_value(self) -> bool:
        return self.argument_hint is not None and "<" in self.argument_hint

    def matches(self, query: str) -> bool:
        needle = query.casefold().strip()
        return any(
            candidate.casefold().startswith(needle)
            for candidate in (self.value, self.display_label)
            if candidate
        )


def matching_arguments(
    command: TuiCommand,
    argument: str,
) -> tuple[TuiCommandArgument, ...]:
    query, separator, remainder = argument.lstrip().partition(" ")
    if separator:
        return tuple(
            option
            for option in command.argument_options
            if option.value.casefold() == query.casefold()
            and (not remainder.strip() or option.argument_hint or option.is_suggestion)
        )
    return tuple(option for option in command.argument_options if option.matches(query))


def argument_suggestion(
    command: TuiCommand,
    argument: str,
    selected: TuiCommandArgument | None,
) -> str:
    normalized = argument.lstrip()
    if not normalized:
        return command.input_hint or ""
    query, separator, remainder = normalized.partition(" ")
    if (
        selected is not None
        and not separator
        and selected.value.casefold().startswith(query.casefold())
    ):
        completion = selected.value[len(query) :]
        suffix = f" {selected.input_hint}" if selected.input_hint else ""
        return completion + suffix
    if selected is not None and separator and selected.value.casefold() == query.casefold():
        if selected.argument_hint and not remainder:
            return selected.input_hint
        return ""
    return ""


def _input_format(hint: str | None) -> str:
    """Project display grammar onto text that may be inserted into the composer."""

    return hint.translate(str.maketrans("", "", "[]")).strip() if hint else ""


def _split_usage_branches(usage: str) -> tuple[str, ...]:
    """Split a display grammar on top-level alternatives."""

    pairs = {"[": "]", "(": ")", "{": "}", "<": ">"}
    closing = set(pairs.values())
    stack: list[str] = []
    branches: list[str] = []
    start = 0
    for index, character in enumerate(usage):
        if character in pairs:
            stack.append(pairs[character])
        elif character in closing:
            if stack and stack[-1] == character:
                stack.pop()
        elif character == "|" and not stack:
            branches.append(usage[start:index].strip())
            start = index + 1
    branches.append(usage[start:].strip())
    return tuple(branch for branch in branches if branch)


def _bracket_choices(branch: str) -> tuple[str, ...] | None:
    if not (branch.startswith("[") and branch.endswith("]")):
        return None
    choices = tuple(choice.strip() for choice in branch[1:-1].split("|"))
    if len(choices) < 2 or any(not choice or " " in choice for choice in choices):
        return None
    return choices

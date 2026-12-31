from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING

from ouro.tui.terminal.presentation import (
    APPROVAL_DESCRIPTIONS,
    APPROVAL_MODE_LABELS,
    MODEL_THINKING_LABEL,
    TOOL_APPROVAL_LABEL,
)

if TYPE_CHECKING:
    from ouro.config.plugin_settings import PluginCommandView
    from ouro.tui.runtime.state import SessionCapability
    from ouro.tui.ui.menu_parts import MenuDestination
    from ouro.tui.workspace.commands import Commands
    from ouro.tui.workspace.completion import CommandCompletion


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


@dataclass(frozen=True, slots=True)
class TuiCommand:
    name: str
    title: str
    description: str
    argument_hint: str | None = None
    aliases: tuple[str, ...] = ()
    argument_options: tuple[TuiCommandArgument, ...] = ()
    freeform_arguments: bool = False
    execute: Callable[[Commands, str, str | None], object] | None = None
    complete: Callable[[CommandCompletion, TuiCommand], TuiCommand] | None = None
    capability: SessionCapability = "submit"
    destination: MenuDestination | None = None
    menu: tuple[str, str] | None = None
    standalone: str | None = None
    needs_history: bool = False
    restore_on_switch: bool = False
    refresh_models: bool = False
    presence_toggle: bool = False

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


TUI_COMMANDS: tuple[TuiCommand, ...] = (
    TuiCommand(
        "/export",
        "Export current session",
        "Save the current session and attachments",
        execute=lambda c, argument, source: c.actions.data_transfer.export_session(
            c.win.state.session.visible_id
        ),
        standalone="export this conversation",
        capability="browse",
    ),
    TuiCommand(
        "/new",
        "New session",
        "Start a clean conversation",
        execute=lambda c, argument, source: c.sessions.new_session(),
        capability="browse",
        menu=("Sessions", "new_session"),
    ),
    TuiCommand(
        "/btw",
        "Side conversation",
        "Start a new side conversation with the main conversation's context",
        execute=lambda c, argument, source: c.command_btw(argument),
        restore_on_switch=True,
    ),
    TuiCommand(
        "/continue",
        "Continue task",
        "Resume an interrupted task",
        execute=lambda c, argument, source: c.win.start(
            partial(c.continue_session, source), group="session-history"
        ),
        standalone="continue this conversation",
    ),
    TuiCommand(
        "/edit",
        "Edit message",
        "Replace a user message and run again from there",
        "[#N]",
        freeform_arguments=True,
        execute=lambda c, argument, source: c.command_edit(argument),
        complete=lambda c, item: replace(
            item, argument_options=c.user_message_arguments(direct_only=True)
        ),
        needs_history=True,
    ),
    TuiCommand(
        "/workspace",
        "Workspace",
        "Choose a working folder or clear recent folders",
        "[clear|<path>]",
        freeform_arguments=True,
        execute=lambda c, argument, source: c.command_workspace(argument),
        complete=lambda c, item: c.workspace_command(item),
    ),
    TuiCommand(
        "/sessions",
        "Open session",
        "Browse saved conversations",
        aliases=("/resume",),
        destination="sessions",
        capability="browse",
        menu=("Sessions", "sessions"),
    ),
    TuiCommand(
        "/actions",
        "Open actions",
        "Open the action menu",
        aliases=("/menu",),
        destination="actions",
        capability="browse",
    ),
    TuiCommand(
        "/fork",
        "Copy conversation",
        "Continue from a copy of this conversation",
        "[full|#N]",
        aliases=("/branch",),
        execute=lambda c, argument, source: c.command_fork(argument),
        complete=lambda c, item: replace(item, argument_options=c.fork_arguments()),
        needs_history=True,
    ),
    TuiCommand(
        "/model",
        "Select model",
        "Select the model used by this conversation",
        "<model>",
        execute=lambda c, argument, source: c.models.select_model(argument) if argument else None,
        complete=lambda c, item: c.model_command(item),
        refresh_models=True,
    ),
    TuiCommand(
        "/approval",
        TOOL_APPROVAL_LABEL,
        "Choose session tool approval mode (Tab toggles away)",
        "[ask|review|auto]",
        freeform_arguments=True,
        argument_options=tuple(
            TuiCommandArgument(APPROVAL_MODE_LABELS[value], description)
            for value, description in APPROVAL_DESCRIPTIONS.items()
        ),
        execute=lambda c, argument, source: (
            c.models.apply_approval_command(argument) if argument else c.open_approval_command()
        ),
        complete=lambda c, item: replace(item, argument_options=c.approval_arguments()),
        presence_toggle=True,
    ),
    TuiCommand(
        "/thinking",
        MODEL_THINKING_LABEL,
        "Choose how much the model thinks",
        "[setting]",
        aliases=("/reasoning",),
        execute=lambda c, argument, source: (
            c.models.set_reasoning(argument.casefold())
            if argument
            else c.models.action_thinking_settings()
        ),
        complete=lambda c, item: c.thinking_command(item),
    ),
    TuiCommand(
        "/thoughts",
        "Thinking display",
        "Show or hide model thinking",
        "[expand|collapse]",
        argument_options=(
            TuiCommandArgument("expand", "Show model thinking"),
            TuiCommandArgument("collapse", "Hide model thinking"),
        ),
        execute=lambda c, argument, source: (
            c.win.set_reasoning_expanded(argument.casefold()) if argument else None
        ),
    ),
    TuiCommand(
        "/context",
        "Model context",
        "Show the latest model request and its completed reply",
        "[session_id]",
        freeform_arguments=True,
        execute=lambda c, argument, source: c.command_context(argument),
        capability="browse",
    ),
    TuiCommand(
        "/compact",
        "Compact context",
        "Compress older conversation history to free up space",
        execute=lambda c, argument, source: (
            c.win.start(c.compact_session, exclusive=True, group="compaction")
            if not argument
            else None
        ),
    ),
    TuiCommand(
        "/summary",
        "Session summary",
        "Show the latest saved summary for the current session",
        execute=lambda c, argument, source: c.win.start(
            c.show_session_summaries, exclusive=True, group="session-summary"
        ),
        standalone="view conversation summaries",
        capability="browse",
    ),
    TuiCommand(
        "/unqueue",
        "Edit queued message",
        "Move a waiting message back to the input box",
        "<queued-message>",
        execute=lambda c, argument, source: c.unqueue_message(argument) if argument else None,
        complete=lambda c, item: replace(item, argument_options=c.queued_input_arguments()),
    ),
    TuiCommand(
        "/navigate",
        "Jump to message",
        "Jump to the top, bottom, or a specific user message",
        "[target]",
        execute=lambda c, argument, source: c.sessions.history.navigate_to(argument),
        capability="browse",
        complete=lambda c, item: replace(item, argument_options=c.navigate_options()),
    ),
    TuiCommand(
        "/abort",
        "Stop task",
        "Stop the current task",
        execute=lambda c, argument, source: c.action_abort(),
    ),
    TuiCommand(
        "/help",
        "Keyboard help",
        "Show shortcuts and commands",
        destination="help",
        capability="browse",
        menu=("Support", "help"),
    ),
    TuiCommand(
        "/quit",
        "Quit OURO",
        "Close the app",
        aliases=("/exit",),
        execute=lambda c, argument, source: c.win.app.action_quit(),
        capability="browse",
    ),
)


REFERENCE_COMMANDS = (
    TuiCommand("@file", "Reference files", "Choose files", "<file>"),
    TuiCommand("@skill", "Reference skills", "Choose skills", "<skill>"),
    TuiCommand("@session", "Reference sessions", "Choose related conversations", "<session>"),
)


def matching_commands(
    query: str,
    commands: tuple[TuiCommand, ...] = TUI_COMMANDS,
) -> tuple[TuiCommand, ...]:
    if not query.startswith(("/", "@")) or any(character.isspace() for character in query):
        return ()
    return tuple(command for command in commands if command.matches(query))


def resolve_command(
    value: str,
    commands: tuple[TuiCommand, ...] = TUI_COMMANDS,
) -> tuple[TuiCommand | None, str]:
    command_text, _, argument = value.strip().partition(" ")
    return command_named(command_text, commands), argument.strip()


def command_named(name: str, commands: tuple[TuiCommand, ...] = TUI_COMMANDS) -> TuiCommand | None:
    normalized = name.casefold()
    for command in commands:
        if command.name.casefold() == normalized or any(
            alias.casefold() == normalized for alias in command.aliases
        ):
            return command
    return None


def plugin_command_options(
    commands: tuple[PluginCommandView, ...], *, separator: str
) -> tuple[TuiCommand, ...]:
    counts = Counter(item.name for item in commands)
    result = []
    for item in commands:
        name = f"/{item.name}"
        if counts[item.name] > 1 or command_named(name) is not None:
            name = f"/{item.command_id}"
        command = TuiCommand(
            name=name,
            title=item.description or f"Plugin command{separator}{item.plugin_id}",
            description=f"Plugin: {item.plugin_id}",
            argument_hint=item.usage or None,
            argument_options=tuple(
                TuiCommandArgument(
                    option.value, option.description, argument_hint=option.usage or None
                )
                for option in item.argument_options
            ),
        )
        result.append(replace(command, freeform_arguments=bool(command.input_hint)))
    return tuple(result)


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


HELP_SHORTCUTS = (
    ("Enter", "send / queue / confirm", "Ctrl+Enter", "new line"),
    ("Ctrl+G", "guide current task", "↑ / ↓", "cursor / history when empty"),
    ("Ctrl+N", "new session", "Ctrl+O", "sessions"),
    ("Ctrl+T", "tasks", "Ctrl+S", "skills"),
    ("Alt+T", "cycle model thinking", "Alt+A", "cycle tool approval"),
    (
        "Alt+← / Alt+→",
        "previous / next session node",
        "Alt+↑ / Alt+↓",
        "previous / next user message or approval page",
    ),
    ("Alt+P", "plugins", "Ctrl+P", "actions"),
    ("F1", "help", "Alt+Home / Alt+End", "conversation top / bottom"),
    ("Ctrl+← / Ctrl+→", "move by word", "Ctrl+A", "select input / toggle all filtered choices"),
    ("Ctrl+Home / Ctrl+End", "input start / end", "Ctrl+C", "copy selection / stop task"),
    ("Ctrl+X / Ctrl+V", "cut / paste", "Ctrl+Z / Ctrl+Y", "undo / redo in composer"),
    ("Tab", "focus / switch menu domain", "Space", "toggle multi-selection"),
    ("Ctrl+Q", "quit", "Esc", "close menu"),
)

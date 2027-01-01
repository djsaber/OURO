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
from ouro.tui.workspace.composer.catalog import TuiCommand, TuiCommandArgument

if TYPE_CHECKING:
    from ouro.config.plugin_settings import PluginCommandView
    from ouro.tui.workspace.commands import Commands
    from ouro.tui.workspace.completion import CommandCompletion


@dataclass(frozen=True, slots=True)
class Command(TuiCommand):
    execute: Callable[[Commands, str, str | None], object] | None = None
    complete: Callable[[CommandCompletion, Command], Command] | None = None


EDIT_COMMAND = Command(
    "/edit",
    "Edit message",
    "Replace a user message and run again from there",
    "[#N]",
    freeform_arguments=True,
    capability="control",
    execute=lambda c, argument, source: c.command_edit(argument),
    complete=lambda c, item: replace(
        item, argument_options=c.user_message_arguments(direct_only=True)
    ),
    needs_history=True,
)

APPROVAL_COMMAND = Command(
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
    capability="configure",
    presence_toggle=True,
)

TUI_COMMANDS: tuple[Command, ...] = (
    Command(
        "/export",
        "Export current session",
        "Save the current session and attachments",
        execute=lambda c, argument, source: c.actions.data_transfer.export_session(
            c.win.state.session.visible_id
        ),
        standalone="export this conversation",
        capability="browse",
    ),
    Command(
        "/new",
        "New session",
        "Start a clean conversation",
        execute=lambda c, argument, source: c.sessions.new_session(),
        capability="browse",
        menu=("Sessions", "new_session"),
    ),
    Command(
        "/btw",
        "Side conversation",
        "Start a new side conversation with the main conversation's context",
        execute=lambda c, argument, source: c.command_btw(),
        capability="branch",
        standalone="start a side conversation",
        restore_on_switch=True,
    ),
    Command(
        "/continue",
        "Continue task",
        "Resume an interrupted task",
        capability="control",
        execute=lambda c, argument, source: c.win.start(
            partial(c.continue_session, source), group="session-history"
        ),
        standalone="continue this conversation",
    ),
    EDIT_COMMAND,
    Command(
        "/workspace",
        "Workspace",
        "Choose a working folder or clear recent folders",
        "[clear|<path>]",
        freeform_arguments=True,
        execute=lambda c, argument, source: c.command_workspace(argument),
        complete=lambda c, item: c.workspace_command(item),
        capability="configure",
    ),
    Command(
        "/sessions",
        "Open session",
        "Browse saved conversations",
        aliases=("/resume",),
        destination="sessions",
        capability="browse",
        menu=("Sessions", "sessions"),
    ),
    Command(
        "/actions",
        "Open actions",
        "Open the action menu",
        aliases=("/menu",),
        destination="actions",
        capability="browse",
    ),
    Command(
        "/fork",
        "Copy conversation",
        "Continue from a copy of this conversation",
        "[full|#N]",
        aliases=("/branch",),
        execute=lambda c, argument, source: c.command_fork(argument),
        complete=lambda c, item: replace(item, argument_options=c.fork_arguments()),
        needs_history=True,
        capability="branch",
    ),
    Command(
        "/model",
        "Select model",
        "Select the model used by this conversation",
        "<model>",
        execute=lambda c, argument, source: c.models.select_model(argument) if argument else None,
        complete=lambda c, item: c.model_command(item),
        refresh_models=True,
        capability="configure",
    ),
    APPROVAL_COMMAND,
    Command(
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
        capability="configure",
        complete=lambda c, item: c.thinking_command(item),
    ),
    Command(
        "/thoughts",
        "Thinking display",
        "Show or hide model thinking",
        "[expand|collapse]",
        capability="browse",
        argument_options=(
            TuiCommandArgument("expand", "Show model thinking"),
            TuiCommandArgument("collapse", "Hide model thinking"),
        ),
        execute=lambda c, argument, source: (
            c.win.set_reasoning_expanded(argument.casefold()) if argument else None
        ),
    ),
    Command(
        "/context",
        "Model context",
        "Show the latest model request and its completed reply",
        "[session_id]",
        freeform_arguments=True,
        execute=lambda c, argument, source: c.command_context(argument),
        capability="browse",
        execute_on_select=True,
    ),
    Command(
        "/compact",
        "Compact context",
        "Compress older conversation history to free up space",
        capability="control",
        execute=lambda c, argument, source: (
            c.win.start(c.compact_session, exclusive=True, group="compaction")
            if not argument
            else None
        ),
    ),
    Command(
        "/summary",
        "Session summary",
        "Show the latest saved summary for the current session",
        execute=lambda c, argument, source: c.win.start(
            c.show_session_summaries, exclusive=True, group="session-summary"
        ),
        standalone="view conversation summaries",
        capability="browse",
    ),
    Command(
        "/unqueue",
        "Edit queued message",
        "Move a waiting message back to the input box",
        "<queued-message>",
        execute=lambda c, argument, source: c.unqueue_message(argument) if argument else None,
        complete=lambda c, item: replace(item, argument_options=c.queued_input_arguments()),
        capability="control",
    ),
    Command(
        "/navigate",
        "Jump to message",
        "Jump to the top, bottom, or a specific user message",
        "[target]",
        execute=lambda c, argument, source: c.sessions.history.navigate_to(argument),
        capability="browse",
        complete=lambda c, item: replace(item, argument_options=c.navigate_options()),
    ),
    Command(
        "/abort",
        "Stop task",
        "Stop the current task",
        execute=lambda c, argument, source: c.action_abort(),
        capability="control",
    ),
    Command(
        "/help",
        "Keyboard help",
        "Show shortcuts and commands",
        destination="help",
        capability="browse",
        menu=("Support", "help"),
    ),
    Command(
        "/quit",
        "Quit OURO",
        "Close the app",
        aliases=("/exit",),
        execute=lambda c, argument, source: c.win.app.action_quit(),
        capability="browse",
    ),
)


REFERENCE_COMMANDS = (
    Command("@file", "Reference files", "Choose files", "<file>"),
    Command("@skill", "Reference skills", "Choose skills", "<skill>"),
    Command("@session", "Reference sessions", "Choose related conversations", "<session>"),
)


def matching_commands(
    query: str,
    commands: tuple[Command, ...] = TUI_COMMANDS,
) -> tuple[Command, ...]:
    if not query.startswith(("/", "@")) or any(character.isspace() for character in query):
        return ()
    return tuple(command for command in commands if command.matches(query))


def resolve_command(
    value: str,
    commands: tuple[Command, ...] = TUI_COMMANDS,
) -> tuple[Command | None, str]:
    command_text, _, argument = value.strip().partition(" ")
    return command_named(command_text, commands), argument.strip()


def command_named(name: str, commands: tuple[Command, ...] = TUI_COMMANDS) -> Command | None:
    normalized = name.casefold()
    for command in commands:
        if command.name.casefold() == normalized or any(
            alias.casefold() == normalized for alias in command.aliases
        ):
            return command
    return None


def plugin_command_options(
    commands: tuple[PluginCommandView, ...], *, separator: str
) -> tuple[Command, ...]:
    counts = Counter(item.name for item in commands)
    result = []
    for item in commands:
        name = f"/{item.name}"
        if counts[item.name] > 1 or command_named(name) is not None:
            name = f"/{item.command_id}"
        command = Command(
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
        "jump by message / scroll questions or approvals",
    ),
    (
        "PageUp / PageDown",
        "scroll questions or tool arguments",
        "Tab / Esc",
        "type a reply / return to choices",
    ),
    ("Alt+P", "plugins", "Ctrl+P", "actions"),
    ("F1", "help", "Alt+Home / Alt+End", "conversation top / bottom"),
    ("Ctrl+← / Ctrl+→", "move by word", "Ctrl+A", "select input / toggle all filtered choices"),
    ("Ctrl+Home / Ctrl+End", "input start / end", "Ctrl+C", "copy selection / stop task"),
    ("Ctrl+X / Ctrl+V", "cut / paste", "Ctrl+Z / Ctrl+Y", "undo / redo in composer"),
    ("Tab", "focus / switch menu domain", "Space", "toggle multi-selection"),
    ("Ctrl+Q", "quit", "Esc", "close menu"),
)

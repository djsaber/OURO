import re
from dataclasses import dataclass

_BUDGET_PREFIX = re.compile(r"--token-budget(?:\s+|=)(\S+)(?:\s+|$)")
_BUDGET_OPTION = re.compile(r"--(?:no-)?token-budget(?=\s|=|$)")


@dataclass(frozen=True)
class ParsedGoalCommand:
    action: str
    objective: str | None = None
    token_budget: int | None = None
    clear_budget: bool = False
    error: str | None = None


def parse_goal_command(argument: str) -> ParsedGoalCommand:
    text = argument.strip()
    if not text or text.casefold() == "status":
        return ParsedGoalCommand(action="status")
    parts = text.split(maxsplit=1)
    head, tail = parts[0], parts[1] if len(parts) == 2 else ""
    command = head.casefold()
    if command in {"status", "pause", "cancel"}:
        if tail.strip():
            return ParsedGoalCommand(
                action=command,
                error=f"/goal {command} does not accept additional arguments.",
            )
        return ParsedGoalCommand(action=command)
    if command == "resume":
        budget, clear_budget, remainder, error = _parse_budget_prefix(tail.strip())
        if error is not None:
            return ParsedGoalCommand(action="resume", error=error)
        if remainder:
            return ParsedGoalCommand(
                action="resume",
                error="Usage: /goal resume [--token-budget N | --no-token-budget]",
            )
        return ParsedGoalCommand(action="resume", token_budget=budget, clear_budget=clear_budget)
    if command == "replace":
        budget, clear_budget, objective, error = _parse_budget_prefix(tail.strip())
        if error is not None:
            return ParsedGoalCommand(action="replace", error=error)
        if not objective:
            return ParsedGoalCommand(
                action="replace",
                error="Usage: /goal replace [--token-budget N | --no-token-budget] <objective>",
            )
        return ParsedGoalCommand(
            action="replace", objective=objective, token_budget=budget, clear_budget=clear_budget
        )
    budget, clear_budget, objective, error = _parse_budget_prefix(text)
    if error is not None:
        return ParsedGoalCommand(action="create", error=error)
    if not objective:
        return ParsedGoalCommand(action="create", error="Goal objective cannot be empty.")
    return ParsedGoalCommand(
        action="create", objective=objective, token_budget=budget, clear_budget=clear_budget
    )


def _parse_budget_prefix(text: str) -> tuple[int | None, bool, str, str | None]:
    budget = None
    clear_budget = False
    option = _BUDGET_OPTION.match(text)
    if option is None:
        return None, False, text, None
    if option.group() == "--no-token-budget":
        if text[option.end() :].startswith("="):
            return None, False, "", "The --no-token-budget option does not accept a value."
        clear_budget = True
        remainder = text[option.end() :].strip()
    else:
        match = _BUDGET_PREFIX.match(text)
        if match is None:
            return None, False, "", "Token budget syntax is --token-budget N."
        raw_budget = match.group(1)
        if not raw_budget.isdecimal() or int(raw_budget) <= 0:
            return None, False, "", "Token budget must be a positive integer."
        budget = int(raw_budget)
        remainder = text[match.end() :].strip()
    if _BUDGET_OPTION.match(remainder):
        return None, False, "", "Specify only one token budget option."
    return budget, clear_budget, remainder, None

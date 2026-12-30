"""CLI adapter for persistent personal prompt configuration."""

from __future__ import annotations

import argparse
from pathlib import Path

from ouro.bootstrap import build_configuration
from ouro.cli.io import print_json
from ouro.config.presentation import configuration_change
from ouro.config.prompts import PromptConfigSnapshot, PromptDraft
from ouro.kernel.context import compose_system_prompt
from ouro.kernel.errors import ConfigError


def run_prompt_command(args: argparse.Namespace) -> int:
    view = _execute(args)
    action = args.prompt_command or "list"
    if args.json:
        change = (
            None
            if action == "list"
            else configuration_change(
                "prompts",
                {"remove": "removed", "move": "reordered"}.get(action, "saved"),
                "next_request",
            )
        )
        print_json(
            {
                "status": "ok",
                "config_path": str(view.config_path),
                "config": view.config.model_dump(mode="json"),
                "effective_system_prompt": compose_system_prompt(
                    view.config.resolve_system_prompt(), view.config.additional_system_prompt
                ),
                "change": change.model_dump(mode="json") if change else None,
            }
        )
    else:
        print(f"Config: {view.config_path}")
        for kind in ("replacement", "addition"):
            entries = view.config.replacements if kind == "replacement" else view.config.additions
            print(f"{kind.title()} prompts:")
            for position, entry in enumerate(entries, 1):
                state = "enabled" if entry.enabled else "disabled"
                label = entry.description.strip() or " ".join(entry.text.split())[:80]
                print(f"  {position}. [{state}] {label}")
            if not entries:
                print("  (none)")
        if view.config.system_prompt is None:
            print("Using the default base system prompt.")
        if action != "list":
            print("Saved. Applies to the next model request; the current response is unchanged.")
    return 0


def _execute(args: argparse.Namespace) -> PromptConfigSnapshot:
    facade = build_configuration(args.home)
    view = facade.prompts.snapshot()
    action = args.prompt_command or "list"
    if action == "list":
        return view
    current = None
    if action != "add":
        entries = view.config.entries(args.kind)
        if not 1 <= args.number <= len(entries):
            raise ConfigError(f"prompt number must be between 1 and {len(entries)}")
        current = entries[args.number - 1]
    if action in {"add", "edit"}:
        values = current.model_dump(exclude={"id"}) if current is not None else {}
        if args.description is not None:
            values["description"] = args.description
        if args.text is not None:
            values["text"] = args.text
        elif args.file is not None:
            values["text"] = Path(args.file).read_text(encoding="utf-8-sig")
        if args.enabled is not None:
            values["enabled"] = args.enabled
        return facade.prompts.save_entry(
            args.kind,
            PromptDraft.model_validate(values),
            entry_id=current.id if current is not None else None,
        )
    assert current is not None
    if action == "remove":
        return facade.prompts.remove_entry(args.kind, current.id)
    if action in {"enable", "disable"}:
        return facade.prompts.set_enabled(args.kind, current.id, action == "enable")
    if action == "move":
        return facade.prompts.move_entry(args.kind, current.id, args.position)
    raise AssertionError(f"unknown prompt command: {action}")

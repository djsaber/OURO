from collections.abc import Iterable
from functools import partial
from typing import cast

from pydantic import ValidationError

from ouro.config.prompts import PromptConfig, PromptDraft, PromptEntry, PromptKind
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.form import FieldSpec, FormScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.context import WorkflowContext

PROMPT_GROUP_LABELS: dict[PromptKind, str] = {
    "replacement": "ASSISTANT BEHAVIOR",
    "addition": "ADDITIONAL GUIDANCE",
}


def prompt_label(entry: PromptEntry) -> str:
    return entry.description.strip() or " ".join(entry.text.split())[:80]


def prompt_choices(config: PromptConfig) -> tuple[Choice, ...]:
    choices: list[Choice] = []
    for kind in PROMPT_GROUP_LABELS:
        entries = config.replacements if kind == "replacement" else config.additions
        group = PROMPT_GROUP_LABELS[kind]
        group_trailing = (
            "System default active"
            if kind == "replacement" and config.system_prompt is None
            else ""
        )
        for index, entry in enumerate(entries, 1):
            choices.append(
                Choice(
                    f"{kind}:{entry.id}",
                    prompt_label(entry),
                    enabled_state=entry.enabled,
                    trailing=str(index),
                    group=group,
                    group_trailing=group_trailing,
                )
            )
        choices.append(Choice(f"add:{kind}", "+", group=group, group_trailing=group_trailing))
    return tuple(choices)


class PromptEntryScreen(FormScreen):
    def __init__(self, kind: PromptKind, entry: PromptEntry | None = None) -> None:
        self._kind = kind

        super().__init__(
            title=f"{'EDIT' if entry else 'ADD'} {PROMPT_GROUP_LABELS[kind]}",
            values={
                "description": entry.description if entry else "",
                "text": entry.text if entry else "",
            },
            toggles={"enabled": entry.enabled if entry else False},
            strip=False,
        )

    def draft(self) -> PromptDraft:
        return PromptDraft(**self.values, enabled=self.toggles["enabled"])

    def error_message(self, error: Exception) -> str:
        if isinstance(error, ValidationError):
            issue = error.errors(include_url=False)[0]
            return f"{issue['loc'][0]}: {issue['msg']}"
        return str(error)

    def fields(self) -> Iterable[FieldSpec]:
        warning = self._kind == "replacement" and self.toggles["enabled"]
        yield FieldSpec("description", "Description", "PROMPT", empty="Not set")
        yield FieldSpec(
            "text", "Content", "PROMPT", lines=4, trailing=f"{len(self.values['text'])} characters"
        )
        yield FieldSpec(
            "enabled",
            "Status",
            "ACTIVATION",
            "toggle",
            warning=warning,
            description="Enabling overrides OURO's default system prompt." if warning else "",
        )


class PromptWorkflows:
    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation

    async def configure_prompts(self, *, menu: ChoiceScreen) -> None:
        try:
            current = await self._ui.client.config.prompt_configuration()
        except Exception as exc:  # noqa: BLE001 - report configuration errors at the UI boundary.
            self._ui.notify_error(exc, title="Could not load prompts")
            return

        async def refresh() -> tuple[Choice, ...]:
            nonlocal current
            try:
                current = await self._ui.client.config.prompt_configuration()
            except Exception as exc:  # noqa: BLE001 - keep navigation usable after read failures.
                self._ui.notify_error(exc, title="Could not load prompts")
            return prompt_choices(current.config)

        async def select(value: str) -> tuple[Choice, ...] | None:
            with self._ui.reporting("Prompt settings"):
                prefix, identity = value.split(":", 1)
                if prefix == "add":
                    kind = cast(PromptKind, identity)
                    draft = await menu.open_child(PromptEntryScreen(kind))
                    if draft is not None:
                        await self._ui.client.config.save_prompt(
                            kind,
                            cast(PromptDraft, draft),
                            expected_revision=current.config.revision,
                        )
                        self._ui.notify(
                            "Prompt saved. The change applies from the next model request."
                        )
                        return await refresh()
                else:
                    await manage(cast(PromptKind, prefix), identity)
                return None
            return await refresh()

        async def action(
            kind: PromptKind, entry: PromptEntry, position: int, revision: int, value: str
        ) -> tuple[Choice, ...] | None:
            try:
                if value == "edit":
                    draft = await menu.open_child(PromptEntryScreen(kind, entry))
                    if draft is None:
                        return None
                    await self._ui.client.config.save_prompt(
                        kind,
                        cast(PromptDraft, draft),
                        entry_id=entry.id,
                        expected_revision=revision,
                    )
                elif value == "toggle":
                    await self._ui.client.config.set_prompt_enabled(
                        kind, entry.id, not entry.enabled, expected_revision=revision
                    )
                elif value in {"up", "down"}:
                    await self._ui.client.config.move_prompt(
                        kind,
                        entry.id,
                        position + (-1 if value == "up" else 1),
                        expected_revision=revision,
                    )
                elif value == "delete":
                    if not await ConfirmationScreen.ask(
                        menu,
                        "DELETE PROMPT",
                        f"Delete {prompt_label(entry)}?",
                        confirm_label="Delete",
                    ):
                        return None
                    await self._ui.client.config.remove_prompt(
                        kind, entry.id, expected_revision=revision
                    )
                else:
                    return None
                self._ui.notify("Prompt changes saved. They apply from the next model request.")
            except Exception as exc:  # noqa: BLE001 - revision and I/O errors stay visible.
                self._ui.notify_error(exc, title="Prompt settings")
            menu.pop_page(choices=await refresh(), initial_value=f"{kind}:{entry.id}")
            return None

        async def manage(kind: PromptKind, entry_id: str) -> None:
            entries = current.config.entries(kind)
            entry = next(item for item in entries if item.id == entry_id)
            position = entries.index(entry) + 1
            revision = current.config.revision

            menu.push_page(
                title=f"PROMPT · {prompt_label(entry)}",
                placeholder=None,
                choices=(
                    Choice("edit", "Edit"),
                    Choice(
                        "toggle",
                        "Disable" if entry.enabled else "Enable",
                        description="Enabling overrides OURO's default system prompt."
                        if kind == "replacement" and not entry.enabled
                        else "",
                        description_accent=(
                            self._ui.theme().danger
                            if kind == "replacement" and not entry.enabled
                            else None
                        ),
                    ),
                    Choice("up", "Move up", disabled=position == 1),
                    Choice("down", "Move down", disabled=position == len(entries)),
                    Choice("delete", "Delete", accent=self._ui.theme().danger, destructive=True),
                ),
                on_select=partial(action, kind, entry, position, revision),
            )

        menu.push_page(
            title="PROMPTS",
            placeholder="Filter prompts…",
            choices=prompt_choices(current.config),
            on_select=select,
            on_refresh=refresh,
        )

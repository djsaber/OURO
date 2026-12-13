import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict
from functools import partial

from ouro.config.views import SkillLoadingView, SkillView
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.menu import ChoiceScreen, open_navigation_menu
from ouro.tui.ui.menu_parts import Choice, display_sort_key
from ouro.tui.workflows.context import WorkflowContext


class SkillWorkflows:
    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation

    async def configure_skill_sources(self, *, menu: ChoiceScreen) -> None:
        selection = self._ui.client.selection.revision
        revision = menu.page_revision
        try:
            policy = await self._ui.client.config.skill_policy()
        except Exception as exc:  # noqa: BLE001 - configuration errors are user-visible.
            self._ui.notify_error(exc, title="Could not load skill sources")
            return

        async def refresh_sources() -> tuple[Choice, ...] | None:
            nonlocal policy
            with self._ui.reporting("Could not load skill sources"):
                policy = await self._ui.client.config.skill_policy()
                if selection != self._ui.client.selection.revision:
                    return None
                return _skill_source_choices(policy)
            return None

        async def select(key: str) -> tuple[Choice, ...] | None:
            nonlocal policy
            if selection != self._ui.client.selection.revision:
                return None
            group, _, value = key.partition(":")
            with self._ui.reporting("Could not save skill loading settings"):
                if group == "domain":
                    policy = await self._ui.client.config.update_skill_discovery(
                        domains={value: not policy.domains[value]}
                    )
                elif group == "granularity":
                    policy = await self._ui.client.config.update_skill_discovery(
                        granularities={value: not policy.granularities[value]}
                    )
                if selection == self._ui.client.selection.revision:
                    return _skill_source_choices(policy)
                return None
            return None

        if (
            not menu.is_attached
            or menu.page_revision != revision
            or selection != self._ui.client.selection.revision
        ):
            return
        choices = _skill_source_choices(policy)
        hint = self._ui.theme().inline_separator.join(
            ("↑/↓ move", "←/→ group", "Enter toggle", "Esc back")
        )
        menu.push_page(
            title="SKILL SOURCES",
            placeholder=None,
            choices=choices,
            on_select=select,
            on_refresh=refresh_sources,
            interaction_hint=hint,
        )

    async def choose_skills(
        self, *, menu: ChoiceScreen | None = None, switch: bool = False
    ) -> None:
        revision = menu.page_revision if menu is not None else None
        selection = self._ui.client.selection.revision
        skills: dict[str, SkillView] = {}
        issues: tuple[Choice, ...] = ()

        def choices() -> tuple[Choice, ...]:
            return (*_skill_choices(skills.values(), theme=self._ui.theme()), *issues)

        async def refresh_skills() -> tuple[Choice, ...] | None:
            nonlocal skills, issues
            with self._ui.reporting("Could not load skills"):
                with self._ui.loading(None):
                    host = self._ui.client
                    refreshed = await host.config.skill_catalog()
                if selection != self._ui.client.selection.revision:
                    return None
                skills = {
                    json.dumps(
                        asdict(skill.identity), ensure_ascii=False, separators=(",", ":")
                    ): skill
                    for skill in refreshed.skills
                }
                issues = tuple(
                    Choice(
                        f"issue:{i}",
                        issue.path,
                        description=f"{issue.scope} · {issue.message}",
                        disabled=True,
                    )
                    for i, issue in enumerate(refreshed.diagnostics)
                )
                return choices()
            return None

        async def toggle(key: str, skill: SkillView, selected: str) -> tuple[Choice, ...] | None:
            revision = skill_menu.page_revision
            if selection != self._ui.client.selection.revision:
                return None
            enabled = selected == "enable"
            try:
                await self._ui.client.config.set_skill_enabled(skill.identity, enabled=enabled)
            except Exception as exc:  # noqa: BLE001
                self._ui.notify_error(exc, title="Could not change the skill status")
                return None
            if (
                not skill_menu.is_attached
                or skill_menu.page_revision != revision
                or selection != self._ui.client.selection.revision
            ):
                return None
            updated = skill.model_copy(update={"enabled": enabled})
            skills[key] = updated
            skill_menu.update_parent_choices(choices(), initial_value=key)
            return _skill_management_choices(updated)

        async def select_skill(key: str) -> tuple[Choice, ...] | None:
            if selection != self._ui.client.selection.revision:
                return None
            skill = skills.get(key)
            if skill is None:
                return None

            skill_menu.push_page(
                title=f"SKILL{self._ui.theme().inline_separator}{skill.name}",
                description=f"{skill.description}\n\n{skill.location}",
                placeholder=None,
                choices=_skill_management_choices(skill),
                on_select=partial(toggle, key, skill),
            )

            return None

        initial_choices = await refresh_skills()
        if initial_choices is None:
            return
        if menu is not None and (not menu.is_attached or menu.page_revision != revision):
            return
        skill_menu = open_navigation_menu(
            self._ui.show,
            menu,
            switch=switch,
            navigation_id="skills",
            title="SKILLS",
            placeholder="Filter skills…",
            choices=initial_choices,
            on_select=select_skill,
            on_refresh=refresh_skills,
        )


def _skill_choice(
    skill: SkillView, *, theme: TuiTheme = DEFAULT_TUI_THEME, show_location: bool = False
) -> Choice:
    return Choice(
        json.dumps(asdict(skill.identity), ensure_ascii=False, separators=(",", ":")),
        f"{skill.name} ({skill.identity.folder})"
        if show_location and skill.identity.folder != skill.name
        else skill.name,
        description=skill.location if show_location else "",
        trailing=skill.identity.scope if show_location else _skill_source_label(skill, theme=theme),
        enabled_state=skill.enabled,
        trailing_badge="" if skill.enabled else "Disabled",
    )


def _skill_source_label(skill: SkillView, *, theme: TuiTheme) -> str:
    if skill.source == "plugin":
        name = skill.plugin_name or skill.plugin_id
        return theme.inline_separator.join((name, "plugin")) if name else "plugin"
    return theme.inline_separator.join((skill.origin, skill.source))


def _skill_choices(
    skills: Iterable[SkillView], *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    ordered = sorted(
        skills,
        key=lambda skill: (
            skill.source == "plugin",
            _skill_source_label(skill, theme=theme).casefold(),
            display_sort_key(skill.name, fallback=skill.name),
        ),
    )
    names = Counter(skill.name for skill in ordered)
    return tuple(
        _skill_choice(skill, theme=theme, show_location=names[skill.name] > 1) for skill in ordered
    )


def _skill_source_choices(policy: SkillLoadingView) -> tuple[Choice, ...]:
    labels = {"agents": "Agents", "ouro": "OURO", "codex": "Codex", "claude": "Claude Code"}
    choices = [
        Choice(
            f"domain:{key}",
            labels[key],
            trailing="On" if enabled else "Off",
            enabled_state=enabled,
            group="DOMAINS",
        )
        for key, enabled in policy.domains.items()
    ]
    choices.extend(
        Choice(
            f"granularity:{key}",
            key.title(),
            trailing="On" if enabled else "Off",
            enabled_state=enabled,
            group="GRANULARITY",
        )
        for key, enabled in policy.granularities.items()
    )
    return tuple(choices)


def _skill_management_choices(skill: SkillView) -> tuple[Choice, ...]:
    return (
        Choice("disable" if skill.enabled else "enable", "Disable" if skill.enabled else "Enable"),
    )

from calendar import month_name
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal, Protocol

from rich.text import Text

from ouro.tui.runtime.models import SessionCatalogEntry
from ouro.tui.runtime.preferences import SessionGrouping
from ouro.tui.runtime.state import DisplayState, SessionState
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.editors import Confirmation, EditableChoiceScreen, MultiChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice, MenuDestination
from ouro.tui.workflows.context import WorkflowContext

_MENU_SESSIONS: MenuDestination = "sessions"

_SESSION_TITLE_MAX_CELLS = 56


_SESSION_DOMAIN_LABELS = {
    "default": "USER",
    "task": "TASK",
    "subagent": "SUBAGENT",
    "archived": "ARCHIVED",
}


_SESSION_GROUPING_LABELS: dict[SessionGrouping, str] = {
    "date": "By date",
    "workspace": "By workspace",
}


def _truncate_session_title(title: str) -> str:
    rendered = Text(title)
    rendered.truncate(_SESSION_TITLE_MAX_CELLS, overflow="ellipsis")
    return rendered.plain


def _session_choice_label(item: SessionCatalogEntry, *, theme: TuiTheme) -> str:
    title = item.title
    if item.kind == "primary" and item.lineage and item.lineage.kind == "branch":
        title = f"forked{theme.inline_separator}{title}"
    if item.pinned:
        title = f"★ {title}"
    return _truncate_session_title(title)


def _has_navigation_node(item: SessionCatalogEntry) -> bool:
    return item.kind == "primary" and not item.archived and item.catalog_error is None


def _side_session_nodes(related: Iterable[SessionCatalogEntry]) -> tuple[SessionCatalogEntry, ...]:
    visible = {item.session_id: item for item in related if _has_navigation_node(item)}

    def node_order(item: SessionCatalogEntry) -> tuple[float, str, bool, float, str]:
        owner = visible.get(item.side_source_id or "", item)
        return (
            owner.created_at.timestamp() if owner.created_at else float("-inf"),
            owner.session_id,
            owner is not item,
            item.created_at.timestamp() if item.created_at else float("-inf"),
            item.session_id,
        )

    return tuple(sorted(visible.values(), key=node_order, reverse=True))


def _session_open_targets(
    sessions: tuple[SessionCatalogEntry, ...],
) -> tuple[SessionCatalogEntry, ...]:
    navigable = {item.session_id for item in sessions if _has_navigation_node(item)}
    return tuple(
        item
        for item in sessions
        if item.side_source_id not in navigable or item.session_id not in navigable
    )


def _sessions_in_domain(
    sessions: tuple[SessionCatalogEntry, ...], domain: str
) -> tuple[SessionCatalogEntry, ...]:
    if domain == "archived":
        return tuple(item for item in sessions if item.archived)
    return tuple(
        item
        for item in sessions
        if not item.archived
        and (
            item.kind == "subagent"
            if domain == "subagent"
            else item.kind != "subagent" and (item.namespace or "default") == domain
        )
    )


def _session_choices(
    sessions: tuple[SessionCatalogEntry, ...],
    *,
    selected_session_id: str | None = None,
    today: date | None = None,
    grouping: SessionGrouping = "date",
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> tuple[Choice, ...]:
    local_today = today or datetime.now().astimezone().date()
    groups: dict[str, list[Choice]] = {}
    for item in sessions:
        group = (
            item.workspace or "No workspace"
            if grouping == "workspace"
            else _session_date_group(item.last_activity_at, today=local_today)
        )
        groups.setdefault(group, []).append(
            Choice(
                value=item.session_id,
                label=_session_choice_label(item, theme=theme),
                edit_value=item.title,
                trailing="index error" if item.catalog_error is not None else item.catalog_status,
                accent=(theme.failure if item.catalog_error is not None else None),
                marker=(
                    theme.selected_choice_marker if item.session_id == selected_session_id else ""
                ),
                group=group,
            )
        )
    return tuple(choice for group_choices in groups.values() for choice in group_choices)


def _session_date_group(activity_at: datetime | None, *, today: date) -> str:
    if activity_at is None:
        return "Date unavailable"
    activity_date = activity_at.astimezone().date()
    age = (today - activity_date).days
    if age <= 0:
        return "Today"
    if age == 1:
        return "Yesterday"
    if age < 7:
        return "Previous 7 days"
    if age < 30:
        return "Previous 30 days"
    return f"{month_name[activity_date.month]} {activity_date.year}"


class SessionActions(Protocol):
    async def open_session(self, session_id: str) -> None: ...
    async def new_session(self) -> None: ...
    def show_session_load_error(self, session_id: str, error: Exception) -> None: ...


@dataclass(eq=False, repr=False)
class SessionMenu:
    nav: WorkflowContext
    session: SessionState
    display: DisplayState
    actions: SessionActions
    set_title: Callable[[str], None]
    forget_history: Callable[[str], None]
    forget_drafts: Callable[[set[str]], Awaitable[None]]
    sync_nodes: Callable[[], None]
    domain: str = field(default="default", init=False)
    catalog: tuple[SessionCatalogEntry, ...] = field(default=(), init=False)

    async def choose_session(
        self,
        *,
        menu: ChoiceScreen | None = None,
        switch: bool = False,
        operation: Literal["open", "rename", "archive", "delete"] = "open",
    ) -> None:
        revision = menu.page_revision if menu is not None else None
        if not await self.refresh_sessions():
            return
        if menu is not None and (not menu.is_attached or menu.page_revision != revision):
            return
        domain = "archived" if operation == "delete" else self.domain
        session_menu: ChoiceScreen

        def choices() -> tuple[Choice, ...]:
            catalog = _session_open_targets(self.catalog) if operation == "open" else self.catalog
            return _session_choices(
                _sessions_in_domain(catalog, domain),
                selected_session_id=self.session.visible_id,
                grouping=self.display.preferences.session_grouping,
                theme=self.nav.theme(),
            )

        def title() -> str:
            label = {
                "open": "SESSION",
                "rename": "RENAME SESSION",
                "archive": "UNARCHIVE SESSIONS" if domain == "archived" else "ARCHIVE SESSIONS",
                "delete": "DELETE SESSIONS",
            }[operation]
            return self.nav.theme().section_separator.join((label, _SESSION_DOMAIN_LABELS[domain]))

        def hint() -> str:
            action = {
                "open": "select",
                "rename": "edit",
                "archive": "confirm",
                "delete": "confirm",
            }[operation]
            return self.nav.theme().inline_separator.join(
                (
                    *(("Tab switch sessions",) if operation != "delete" else ()),
                    "↑/↓ move",
                    "←/→ group",
                    *(("Space toggle", "Ctrl+A all") if operation in {"archive", "delete"} else ()),
                    f"Enter {action}",
                    "Esc back",
                )
            )

        async def refresh_choices() -> tuple[Choice, ...] | None:
            if not await self.refresh_sessions():
                return None
            return choices()

        async def switch_domain() -> None:
            nonlocal domain
            revision = session_menu.page_revision
            if not await self.refresh_sessions():
                return
            if (
                not session_menu.is_attached
                or session_menu.page_revision != revision
                or not session_menu.check_action("switch_domain", ())
            ):
                return
            domains = tuple(_SESSION_DOMAIN_LABELS)
            domain = domains[(domains.index(domain) + 1) % len(domains)]
            self.domain = domain
            if isinstance(session_menu, MultiChoiceScreen):
                session_menu.replace_catalog(
                    title=title(),
                    choices=choices(),
                    confirm_label="Unarchive" if domain == "archived" else "Archive",
                    interaction_hint=hint(),
                )
                return
            session_menu.replace_page(
                navigation_id=_MENU_SESSIONS if operation == "open" else None,
                title=title(),
                placeholder="Filter sessions…",
                choices=choices(),
                on_select=select_session,
                on_tab=switch_domain,
                interaction_hint=hint(),
            )

        async def select_session(session_id: str) -> tuple[Choice, ...] | None:
            session_menu.dismiss(None)
            try:
                await self.actions.open_session(session_id)
            except Exception as exc:  # noqa: BLE001 - one invalid Session must not exit TUI.
                self.actions.show_session_load_error(session_id, exc)
            return None

        async def rename_session(session_id: str, new_title: str) -> tuple[Choice, ...] | None:
            try:
                renamed = await self.nav.client.sessions.rename_session(session_id, new_title)
            except Exception as exc:  # noqa: BLE001
                self.nav.notify_error(exc, title="Could not rename the conversation")
                return None
            if session_id == self.nav.client.selection.session_id:
                self.session.title = renamed
                self.set_title(renamed)
            return await refresh_choices()

        async def archive_selected(session_ids: tuple[str, ...]) -> tuple[Choice, ...] | None:
            archived = domain != "archived"
            with session_menu.loading_choice("__multi_confirm__"):
                try:
                    for session_id in session_ids:
                        await self.nav.client.sessions.set_session_archived(
                            session_id, archived=archived
                        )
                except Exception as exc:  # noqa: BLE001
                    self.nav.notify_error(exc, title="Could not update all selected conversations")
                return await refresh_choices()

        confirmed_members: dict[str, tuple[str, ...]] = {}

        async def deletion_prompt(session_ids: tuple[str, ...]) -> str:
            confirmed_members.clear()
            for sid in session_ids:
                confirmed_members[sid] = await self.nav.client.sessions.deletion_scope(sid)
            members = sorted({member for group in confirmed_members.values() for member in group})
            return f"Move {len(members)} conversations to trash? " + ", ".join(members)

        async def delete_selected(session_ids: tuple[str, ...]) -> tuple[Choice, ...] | None:
            if not await self.refresh_sessions():
                return None
            archived_ids = {item.session_id for item in _sessions_in_domain(self.catalog, domain)}
            if not set(session_ids).issubset(archived_ids):
                self.nav.notify(
                    "Archive the selected conversations before deleting them.", severity="warning"
                )
                return choices()
            current_session_id = self.nav.client.selection.session_id
            removed: set[str] = set()
            try:
                with self.nav.loading("__multi_confirm__"):
                    for session_id in session_ids:
                        if session_id not in removed:
                            removed.update(
                                await self.nav.client.sessions.delete_session(
                                    session_id, confirmed=confirmed_members[session_id]
                                )
                            )
            except Exception as exc:  # noqa: BLE001
                self.nav.notify_error(exc, title="Could not delete the selected conversations")
            await self.forget_drafts(removed)
            if current_session_id in removed or self.session.visible_id in removed:
                await self.actions.new_session()
            for removed_id in removed:
                self.forget_history(removed_id)
            return await refresh_choices()

        if operation in {"archive", "delete"}:
            session_menu = MultiChoiceScreen(
                title=title(),
                placeholder="Filter archived sessions…"
                if operation == "delete"
                else "Filter sessions…",
                choices=choices(),
                on_confirm=delete_selected if operation == "delete" else archive_selected,
                confirmation=Confirmation(
                    "Delete"
                    if operation == "delete"
                    else "Unarchive"
                    if domain == "archived"
                    else "Archive",
                    deletion_prompt if operation == "delete" else "",
                ),
                interaction_hint=hint(),
                on_tab=switch_domain if operation == "archive" else None,
            )
        elif operation == "rename":
            session_menu = EditableChoiceScreen(
                title=title(),
                placeholder="Filter sessions…",
                choices=choices(),
                on_save=rename_session,
                on_tab=switch_domain,
                interaction_hint=hint(),
            )
        else:
            if menu is not None:
                session_menu = menu
                navigate = (
                    menu.replace_page
                    if menu.navigation_id == _MENU_SESSIONS
                    else menu.switch_page
                    if switch
                    else menu.push_page
                )
                navigate(
                    navigation_id=_MENU_SESSIONS,
                    title=title(),
                    placeholder="Filter sessions…",
                    choices=choices(),
                    on_select=select_session,
                    on_tab=switch_domain,
                    interaction_hint=hint(),
                )
                return
            session_menu = ChoiceScreen(
                navigation_id=_MENU_SESSIONS,
                title=title(),
                placeholder="Filter sessions…",
                choices=choices(),
                on_select=select_session,
                on_tab=switch_domain,
                interaction_hint=hint(),
            )
        if menu is not None:
            await menu.open_child(session_menu)
        else:
            self.nav.show(session_menu)

    async def refresh_sessions(self) -> bool:
        try:
            self.catalog = await self.nav.client.sessions.list_sessions(include_subagents=True)
        except Exception as exc:  # noqa: BLE001
            self.nav.notify_error(exc, title="Could not refresh the conversation list")
            return False
        owner = self.session.root_id
        if owner is not None:
            source = self.session.source
            source_ids = (source.session_id if source else owner, owner)
            self.session.side_sessions = _side_session_nodes(
                entry for entry in self.catalog if entry.side_source_id in source_ids
            )
            self.sync_nodes()
        return True

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict
from datetime import UTC, datetime, time
from typing import Any, cast
from zoneinfo import ZoneInfo, available_timezones

from pydantic import ValidationError
from tzlocal import get_localzone_name

from ouro.config.models import AvailableModel
from ouro.kernel.permissions import SESSION_APPROVAL_MODES
from ouro.kernel.reasoning import ReasoningRequest, resolve_reasoning
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import DEFAULT_MODEL
from ouro.kernel.task import AgentTaskTarget, TaskRecord
from ouro.tui.runtime.models import TaskConfiguration
from ouro.tui.terminal.presentation import (
    APPROVAL_MODE_LABELS,
    MODEL_THINKING_LABEL,
    THINKING_LABELS,
    TOOL_APPROVAL_LABEL,
)
from ouro.tui.terminal.theme import TuiTheme, theme_for
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction
from ouro.tui.ui.menu import ChoiceScreen, open_navigation_menu
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.context import WorkflowContext
from ouro.tui.workflows.model_choices import (
    approval_choices,
    model_choices,
    model_selection_label,
    reasoning_choices,
    reasoning_request,
)

FREQUENCY_LABELS = {
    "hourly": "Every hour",
    "daily": "Every day",
    "weekdays": "Every weekday",
    "weekly": "Every week",
    "monthly": "Every month",
    "custom": "Custom",
}


SESSION_LABELS = {"new": "New each time", "reuse": "Reuse one session"}

TASK_STATUS_LABELS = {
    "waiting": "Waiting",
    "running": "Running",
    "paused": "Paused",
    "completed": "Completed",
    "failed": "Failed",
    "interrupted": "Interrupted",
}


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class TaskConfigurationScreen(FormScreen[TaskConfiguration]):
    """Edit a draft; application validation and persistence occur only on Save."""

    def __init__(
        self,
        *,
        models: tuple[AvailableModel, ...],
        workspace: str | None,
        default_model: str | None = None,
        system_default_model: AvailableModel | None = None,
        configuration: TaskConfiguration | TaskRecord | None = None,
    ) -> None:
        self._models = models
        self._system_default_model = system_default_model
        self._local_timezone = get_localzone_name()
        config = configuration
        target = config.target if config else None
        schedule = config.schedule if config is not None else None
        timezone = schedule.timezone if schedule else self._local_timezone
        zone = ZoneInfo(timezone)
        values: dict[str, str] = {
            "title": config.title or "" if config else "",
            "description": target.prompt if target else "",
            "workspace": (target.workspace or "") if target else workspace or "",
            "model": (
                target.model
                if target
                else default_model or ""
                if default_model == DEFAULT_MODEL
                or any(model.key == default_model for model in models)
                else ""
            ),
            "approval": target.approval_mode if target else "review",
            "session": target.session_mode if target else "new",
            "frequency": schedule.frequency if schedule else "daily",
            "timezone": timezone,
            "at": schedule.at.isoformat(timespec="minutes") if schedule else "09:00",
            "starts": (schedule.starts_at if schedule else datetime.now(UTC))
            .astimezone(zone)
            .replace(tzinfo=None)
            .isoformat(sep=" "),
            "ends": schedule.ends_at.astimezone(zone).isoformat()
            if schedule and schedule.ends_at
            else "",
            "interval": str(schedule.interval) if schedule else "1",
            "unit": schedule.unit if schedule else "days",
            "weekdays": ",".join(_DAYS[day] for day in schedule.weekdays) if schedule else "",
            "month_day": str(schedule.month_day) if schedule and schedule.month_day else "",
        }
        self._reasoning = (
            ReasoningRequest(**cast(dict[str, Any], target.reasoning))
            if target
            else ReasoningRequest()
        )

        self._initial_reasoning = self._reasoning
        super().__init__(
            title="EDIT TASK" if config else "CREATE TASK",
            values=values,
            toggles={"unattended": target.unattended if target else True},
            save=SaveAction(error_detail=True),
        )

    def has_unsaved_changes(self) -> bool:
        return super().has_unsaved_changes() or self._reasoning != self._initial_reasoning

    def error_message(self, error: Exception) -> str:
        if isinstance(error, ValidationError):
            first = error.errors()[0]
            return f"{'.'.join(str(part) for part in first['loc'])}: {first['msg']}"
        return str(error)

    async def activate(self, selected: str) -> None:
        current = self.values.get(selected, "")
        theme = theme_for(self)
        title = {"frequency": "TASK SCHEDULE", "unit": "REPEAT UNIT"}.get(
            selected, f"TASK {selected.upper()}"
        )
        placeholder = None
        choices: tuple[Choice, ...]
        if selected == "timezone":
            title = "TASK TIME ZONE"
            placeholder = "Search by region or city…"
            zones = await asyncio.to_thread(available_timezones)
            zones.update((self._local_timezone, current))
            choices = tuple(
                Choice(
                    z,
                    z,
                    description="System local time" if z == self._local_timezone else "",
                )
                for z in sorted(zones, key=lambda z: (z != self._local_timezone, z))
            )
        elif selected == "model":
            placeholder = "Filter models…"
            choices = (
                Choice(
                    DEFAULT_MODEL,
                    "Default model",
                    group="MODEL SOURCE",
                    disabled=self._system_default_model is None,
                ),
                *model_choices(self._models, selected=current, theme=theme),
            )
        elif selected == "approval":
            title = TOOL_APPROVAL_LABEL.upper()
            choices = approval_choices(SESSION_APPROVAL_MODES, selected=current, theme=theme)
        elif selected == "reasoning":
            title = MODEL_THINKING_LABEL.upper()
            current = self._reasoning_value()
            choices = self.reasoning_options()
        else:
            labels = {
                "frequency": FREQUENCY_LABELS,
                "session": SESSION_LABELS,
                "unit": {k: k.title() for k in ("minutes", "hours", "days", "weeks", "months")},
            }[selected]
            choices = tuple(Choice(key, label) for key, label in labels.items())
        value = await self.pick(title, choices, placeholder=placeholder, initial_value=current)
        if value is None:
            return
        if selected == "reasoning":
            self._reasoning = reasoning_request(value, self._reasoning)
        else:
            if selected == "model" and current != value:
                self._reasoning = ReasoningRequest()
            self.values[selected] = value

    def reasoning_options(self) -> tuple[Choice, ...]:
        model = self._selected_model()
        if model is None:
            return ()
        return reasoning_choices(
            model.reasoning,
            selected=self._reasoning_value(),
            requested=self._reasoning,
            theme=theme_for(self),
        )

    def _reasoning_value(self) -> str:
        model = self._selected_model()
        if model is not None:
            try:
                return resolve_reasoning(model.reasoning, self._reasoning).effort_variant
            except ValueError:
                pass
        return self._reasoning.effort or self._reasoning.mode

    def draft(self) -> TaskConfiguration:
        values = self.values
        zone = ZoneInfo(values["timezone"])
        frequency = values["frequency"]
        weekdays: tuple[int, ...] = ()
        calendar_weekdays = frequency == "weekly" or (
            frequency == "custom" and values["unit"] in {"days", "weeks", "months"}
        )
        if calendar_weekdays and values["weekdays"].strip():
            try:
                weekdays = tuple(
                    _DAYS.index(day.strip().title()) for day in values["weekdays"].split(",")
                )
            except ValueError as exc:
                raise ValueError("Weekdays: use Mon,Tue,Wed,Thu,Fri,Sat,Sun") from exc
        monthly = frequency == "monthly" or (frequency == "custom" and values["unit"] == "months")
        config = TaskConfiguration(
            title=values["title"].strip() or None,
            target=AgentTaskTarget(
                prompt=values["description"].strip(),
                workspace=values["workspace"].strip(),
                model=values["model"].strip(),
                approval_mode=cast(Any, values["approval"]),
                unattended=self.toggles["unattended"],
                session_mode=cast(Any, values["session"]),
                reasoning=asdict(self._reasoning),
            ),
            schedule=TaskSchedule(
                frequency=cast(Any, frequency),
                timezone=values["timezone"],
                starts_at=_local_datetime(values["starts"], zone),
                ends_at=_local_datetime(values["ends"], zone, end=True) if values["ends"] else None,
                at=time.fromisoformat(values["at"]),
                interval=int(values["interval"]) if frequency == "custom" else 1,
                unit=cast(Any, values["unit"]) if frequency == "custom" else "days",
                weekdays=weekdays,
                month_day=int(values["month_day"]) if monthly and values["month_day"] else None,
            ),
        )
        model = self._selected_model()
        if model is None:
            raise ValueError(
                "Choose an available model or set a default model first."
                if config.target.model == DEFAULT_MODEL
                else "Select an available model"
            )
        resolve_reasoning(model.reasoning, self._reasoning)
        return config

    def fields(self) -> Iterable[FieldSpec | Choice]:
        v = self.values
        theme = theme_for(self)
        hints = {
            "starts": "YYYY-MM-DD HH:MM (local time)",
            "ends": "YYYY-MM-DD or YYYY-MM-DD HH:MM",
            "weekdays": "Mon,Tue,Wed,Thu,Fri,Sat,Sun",
            "at": "HH:MM (only minutes apply)" if v["frequency"] == "hourly" else "HH:MM",
        }

        def text(key: str, label: str, group: str = "SCHEDULE", lines: int = 1) -> FieldSpec:
            display = v[key].split("\n", 1)[0] if lines > 1 else " ".join(v[key].split())
            default = "Required" if key in {"description", "workspace"} else "Default"
            return FieldSpec(
                key,
                label,
                group,
                placeholder=hints.get(key, f"Enter {label.lower()}"),
                lines=lines,
                trailing=display[:80] or ("No end" if key == "ends" else default),
            )

        yield text("title", "Title", "TASK")
        yield text("description", "Instructions", "TASK", 3)
        yield text("workspace", "Workspace", "EXECUTION")
        model = v["model"]
        label = (
            "Default model"
            if model == DEFAULT_MODEL
            else model_selection_label(model, self._models, theme=theme)
            if model
            else "Required"
        )
        yield Choice("model", "Model", group="EXECUTION", trailing=label)
        reasoning = self._reasoning_value()
        yield Choice(
            "reasoning",
            MODEL_THINKING_LABEL,
            group="EXECUTION",
            disabled=not self.reasoning_options(),
            enabled_state=False if reasoning == "disabled" else None,
            trailing=THINKING_LABELS[reasoning],
        )
        yield Choice(
            "session",
            "Session",
            group="EXECUTION",
            trailing=SESSION_LABELS[v["session"]],
        )
        yield Choice(
            "approval",
            "Approval",
            group="APPROVAL",
            group_trailing="Used when creating a new session",
            trailing=APPROVAL_MODE_LABELS.get(v["approval"], v["approval"]),
        )
        yield FieldSpec(
            "unattended",
            "Unattended",
            "APPROVAL",
            "toggle",
            group_trailing="Used when creating a new session",
        )
        freq = v["frequency"]
        custom = freq == "custom"
        calendar = custom and v["unit"] in {"days", "weeks", "months"}
        yield Choice("frequency", "Schedule", group="SCHEDULE", trailing=FREQUENCY_LABELS[freq])
        yield Choice("timezone", "Time zone", group="SCHEDULE", trailing=v["timezone"])
        if not custom or calendar:
            yield text("at", "Time (HH:MM)")
        yield text("starts", "Starts")
        yield text("ends", "Ends")
        if custom:
            yield text("interval", "Repeat every")
            yield Choice("unit", "Repeat unit", group="SCHEDULE", trailing=v["unit"])
        if freq == "weekly" or calendar:
            yield text("weekdays", "Days of week")
        if freq == "monthly" or (custom and v["unit"] == "months"):
            yield text("month_day", "Day of month (1–31)")

    def _selected_model(self) -> AvailableModel | None:
        key = self.values["model"]
        if key == DEFAULT_MODEL:
            return self._system_default_model
        return next((model for model in self._models if model.key == key), None)


def _local_datetime(value: str, zone: ZoneInfo, *, end: bool = False) -> datetime:
    parsed = datetime.fromisoformat(value)
    if end and len(value) == 10:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    if parsed.tzinfo is not None:
        return parsed
    candidate = parsed.replace(tzinfo=zone, fold=0)
    if candidate.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != parsed:
        raise ValueError("This local time does not exist in the selected time zone")
    return candidate


class TaskWorkflows:
    """Expose task configuration and background sessions through the shared menu."""

    def __init__(
        self,
        navigation: WorkflowContext,
        *,
        open_session: Callable[[str], Awaitable[None]],
        sync_status: Callable[[], Awaitable[None]],
    ) -> None:
        self._ui = navigation
        self._open_session = open_session
        self._sync_task_status = sync_status

    async def choose_tasks(self, *, menu: ChoiceScreen | None = None, switch: bool = False) -> None:
        revision = menu.page_revision if menu is not None else None
        offset = 0

        async def choices() -> tuple[Choice, ...]:
            records = await self._ui.client.sessions.tasks(offset=offset)
            await self._sync_task_status()
            rows = [
                Choice(
                    task.task_id,
                    task.title,
                    description=_task_schedule_label(task, self._ui.theme()),
                    trailing=TASK_STATUS_LABELS[task.status],
                    group="TASKS",
                    enabled_state=task.enabled,
                )
                for task in records
            ]
            if not rows:
                rows.append(Choice("empty", "No tasks yet", disabled=True))
            if offset:
                rows.append(Choice("previous", "Previous page", group="PAGES"))
            if len(records) == 100:
                rows.append(Choice("next", "Next page", group="PAGES"))
            return tuple(rows)

        async def select(value: str) -> tuple[Choice, ...] | None:
            nonlocal offset
            with self._ui.reporting("Could not load tasks"):
                if value not in {"next", "previous"}:
                    await self._manage_task(value, menu=task_menu)
                    return None
                offset += 100 if value == "next" else -100
                return await choices()
            return None

        with self._ui.reporting("Could not load tasks"):
            rows = await choices()
            if menu is not None and (not menu.is_attached or menu.page_revision != revision):
                return
            task_menu = open_navigation_menu(
                self._ui.show,
                menu,
                switch=switch,
                navigation_id="tasks",
                retain_for_switching=True,
                title="TASKS",
                placeholder="Filter tasks…",
                choices=rows,
                on_select=select,
                on_refresh=choices,
            )

    async def configure_task(self, task: TaskRecord | None = None, *, menu: ChoiceScreen) -> None:
        with self._ui.reporting("Task settings"):
            config = self._ui.client.config
            models = await config.models()
            system_default_model = await config.configured_default_model()
            default = None
            if task is None:
                default = (
                    DEFAULT_MODEL if system_default_model else (await config.default_model()).key
                )
            screen = TaskConfigurationScreen(
                models=models,
                workspace=self._ui.client.selection.workspace,
                default_model=default,
                system_default_model=system_default_model,
                configuration=task,
            )
            draft = await menu.open_child(screen)
            if draft is None:
                return
            await self._ui.client.sessions.save_task(draft, existing=task)
            await self._sync_task_status()
            self._ui.notify("Task saved")

    async def _delete_task(self, task: TaskRecord, *, menu: ChoiceScreen) -> bool:
        if not await ConfirmationScreen.ask(
            menu,
            "DELETE TASK",
            f"Delete {task.title}? Sessions remain available.",
            confirm_label="Delete",
        ):
            return False
        await self._ui.client.sessions.delete_task(task)
        await self._sync_task_status()
        return True

    async def _manage_task(self, task_id: str, *, menu: ChoiceScreen) -> None:
        task: TaskRecord

        async def choices() -> tuple[Choice, ...]:
            nonlocal task
            task = await self._ui.client.sessions.task(task_id)
            await self._sync_task_status()
            return (
                Choice(
                    "status",
                    TASK_STATUS_LABELS[task.status],
                    description=(
                        task.error or _task_schedule_label(task, self._ui.theme())
                        if task.target.has_absolute_workspace
                        else "Edit the task and specify an absolute workspace before resuming."
                    ),
                    group="STATUS",
                    disabled=True,
                ),
                Choice("history", "History", group="STATUS"),
                Choice("edit", "Edit", group="CONFIGURATION"),
                Choice("toggle", "Pause" if task.enabled else "Resume", group="CONFIGURATION"),
                Choice(
                    "delete",
                    "Delete",
                    accent=self._ui.theme().danger,
                    disabled=task.active_execution_id is not None,
                    destructive=True,
                    group="CONFIGURATION",
                ),
                Choice(
                    "interrupt",
                    "Stop run",
                    disabled=task.active_execution_id is None,
                    group="ACTIONS",
                ),
                Choice("refresh", "Refresh", group="ACTIONS"),
            )

        async def select(value: str) -> tuple[Choice, ...] | None:
            with self._ui.reporting("Task action failed"):
                if value == "edit":
                    await self.configure_task(task, menu=menu)
                elif value == "toggle":
                    await self._ui.client.sessions.set_task_enabled(task, not task.enabled)
                elif value == "interrupt":
                    with self._ui.loading("interrupt"):
                        await self._ui.client.sessions.interrupt_task(task)
                elif value == "history":
                    await self._task_history(task_id, menu=menu)
                    return None
                elif value == "delete" and await self._delete_task(task, menu=menu):
                    await menu.pop_page_refreshed()
                    return None
                return await choices()
            return None

        rows = await choices()
        menu.push_page(
            title=self._ui.theme().section_separator.join(("TASK", task.title)),
            placeholder=None,
            choices=rows,
            on_select=select,
            on_refresh=choices,
        )

    async def _task_history(self, task_id: str, *, menu: ChoiceScreen) -> None:
        sessions: dict[str, str] = {}

        async def choices() -> tuple[Choice, ...]:
            nonlocal sessions
            executions = await self._ui.client.sessions.task_executions(task_id)
            sessions = {item.execution_id: item.session_id for item in executions}
            return tuple(
                Choice(
                    item.execution_id,
                    item.scheduled_at.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                    trailing=TASK_STATUS_LABELS[item.status],
                    description=item.error or "Open session",
                )
                for item in executions
            ) or (Choice("empty", "No runs yet", disabled=True),)

        async def select(execution_id: str) -> tuple[Choice, ...] | None:
            menu.dismiss(None)
            try:
                await self._open_session(sessions[execution_id])
            except Exception as exc:
                self._ui.notify_error(exc, title="Could not open the task conversation")
            return None

        menu.push_page(
            title=self._ui.theme().section_separator.join(("TASK HISTORY", "LATEST 50")),
            placeholder="Filter runs…",
            choices=await choices(),
            on_select=select,
            on_refresh=choices,
        )


def _task_schedule_label(task: TaskRecord, theme: TuiTheme) -> str:
    schedule = task.schedule
    label = FREQUENCY_LABELS[schedule.frequency]
    if schedule.frequency == "custom":
        label = f"Every {schedule.interval} {schedule.unit}"
    if not task.enabled:
        return theme.inline_separator.join((label, "Schedule paused"))
    if task.next_run_at is None:
        return theme.inline_separator.join((label, "Schedule ended"))
    when = task.next_run_at.astimezone(ZoneInfo(schedule.timezone)).strftime("%Y-%m-%d %H:%M")
    return theme.inline_separator.join((label, f"Next {when} ({schedule.timezone})"))

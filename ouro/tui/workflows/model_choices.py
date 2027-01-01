from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import cast

from ouro.config.models import AvailableModel, ModelReasoningState
from ouro.config.reasoning import REASONING_REQUEST
from ouro.kernel.permissions import SESSION_APPROVAL_MODES
from ouro.kernel.reasoning import REASONING_EFFORTS, ReasoningCapability, ReasoningRequest
from ouro.kernel.session import DEFAULT_MODEL
from ouro.tui.runtime.models import TUI_SAFE_APPROVAL_CYCLE, SessionApprovalMode
from ouro.tui.runtime.state import SessionState
from ouro.tui.runtime.status import model_display_label
from ouro.tui.terminal.presentation import (
    APPROVAL_DESCRIPTIONS,
    APPROVAL_MODE_LABELS,
    MODEL_THINKING_LABEL,
    THINKING_LABELS,
    approval_effect_summary,
)
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice, display_sort_key, model_name_sort_key
from ouro.tui.workflows.context import WorkflowContext

REASONING_REQUESTS: dict[str, ReasoningRequest] = {
    "default": ReasoningRequest(),
    "enabled": ReasoningRequest(mode="enabled"),
    "disabled": ReasoningRequest(mode="disabled"),
    **{effort: ReasoningRequest(mode="enabled", effort=effort) for effort in REASONING_EFFORTS},
}


UNAVAILABLE_MODEL_LABEL = "Unavailable model"


SUMMARY_LABELS = {
    "provider_default": "Provider default",
    "auto": "Auto",
    "concise": "Concise",
    "detailed": "Detailed",
    "summarized": "Summarized",
    "omitted": "Omitted",
}


def model_selection_label(
    route: str, models: tuple[AvailableModel, ...], *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> str:
    return _selection_label(next((model for model in models if model.key == route), None), theme)


def _selection_label(model: AvailableModel | None, theme: TuiTheme) -> str:
    if model is None:
        return UNAVAILABLE_MODEL_LABEL
    name = model_display_label(model)
    return (
        theme.inline_separator.join((name, model.provider_display_name))
        if model.provider_display_name
        else name
    )


def approval_choices(
    presets: tuple[str, ...], *, selected: str, theme: TuiTheme
) -> tuple[Choice, ...]:
    return tuple(
        Choice(
            mode,
            APPROVAL_MODE_LABELS.get(mode, mode),
            marker=theme.selected_choice_marker if mode == selected else "",
            trailing=APPROVAL_DESCRIPTIONS[mode],
        )
        for mode in presets
    )


def reasoning_values(capability: ReasoningCapability) -> tuple[str, ...]:
    if capability.activation == "unsupported":
        return ()
    if capability.supported_efforts:
        disabled = ("disabled",) if capability.activation == "toggle" else ()
        return (*disabled, *capability.supported_efforts)
    if capability.activation == "toggle":
        return ("enabled", "disabled")
    return ()


def reasoning_choices(
    capability: ReasoningCapability,
    *,
    selected: str,
    theme: TuiTheme,
    requested: ReasoningRequest | None = None,
) -> tuple[Choice, ...]:
    efforts = tuple(
        Choice(
            value,
            THINKING_LABELS[value],
            enabled_state=value != "disabled",
            marker=theme.selected_choice_marker if value == selected else "",
            group="EFFORT" if capability.supported_summaries else "",
        )
        for value in reasoning_values(capability)
    )
    if not capability.supported_summaries:
        return efforts
    summary = requested.summary if requested is not None else None
    summaries = tuple(
        Choice(
            f"summary:{value}",
            "Endpoint default" if value == "default" else SUMMARY_LABELS[value],
            marker=theme.selected_choice_marker if value == (summary or "default") else "",
            group="SUMMARY",
        )
        for value in ("default", "provider_default", *capability.supported_summaries)
    )
    return (*efforts, *summaries)


def reasoning_request(value: str, current: ReasoningRequest) -> ReasoningRequest:
    """Change one control while preserving the other requested control."""
    if value.startswith("summary:"):
        summary = value.removeprefix("summary:")
        return REASONING_REQUEST.validate_python(
            {**asdict(current), "summary": None if summary == "default" else summary}
        )
    return replace(REASONING_REQUESTS[value], summary=current.summary)


def model_choices(
    models: tuple[AvailableModel, ...],
    *,
    selected: str | None = None,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> tuple[Choice, ...]:
    """Project model routes through the shared provider-grouped menu contract."""

    return tuple(
        Choice(
            model.key,
            model_display_label(model),
            trailing=(
                model.model_id
                if model.display_name and model.display_name.casefold() != model.model_id.casefold()
                else ""
            ),
            marker=theme.selected_choice_marker if model.key == selected else "",
            group=model.provider_display_name or "Other models",
        )
        for model in sorted_models(models)
    )


class ModelSourceMenu:
    """Present conversation, system default and explicit routes in a configuration screen."""

    def __init__(
        self, models: tuple[AvailableModel, ...], *, conversation: Choice, theme: TuiTheme
    ) -> None:
        self._models = models
        self._conversation = conversation
        self._theme = theme
        self._routes: dict[str, AvailableModel] = {}
        for model in models:
            self._routes.setdefault(model.key, model)

    def model(self, key: str) -> AvailableModel | None:
        return self._routes.get(key)

    def label(self, key: str) -> str:
        if key == self._conversation.value:
            return self._conversation.label
        if key == DEFAULT_MODEL:
            return "Default model"
        return _selection_label(self.model(key), self._theme)

    def choices(self, selected: str, *, has_default: bool, theme: TuiTheme) -> tuple[Choice, ...]:
        marker = theme.selected_choice_marker
        choices = [
            replace(
                self._conversation, marker=marker if selected == self._conversation.value else ""
            ),
            Choice(
                DEFAULT_MODEL,
                self.label(DEFAULT_MODEL),
                marker=marker if selected == DEFAULT_MODEL else "",
                group="MODEL SOURCE",
                disabled=not has_default,
            ),
            *model_choices(self._models, selected=selected, theme=theme),
        ]
        if (
            selected not in {self._conversation.value, DEFAULT_MODEL}
            and selected not in self._routes
        ):
            choices.append(
                Choice(
                    selected,
                    UNAVAILABLE_MODEL_LABEL,
                    marker=marker,
                    group="UNAVAILABLE",
                    disabled=True,
                )
            )
        return tuple(choices)


def sorted_models(models: tuple[AvailableModel, ...]) -> tuple[AvailableModel, ...]:
    """Order providers by visible name and their model names largest first."""

    providers: dict[str, list[AvailableModel]] = {}
    for model in models:
        providers.setdefault(model.provider_id, []).append(model)
    return tuple(
        model
        for provider_models in sorted(
            providers.values(),
            key=lambda group: display_sort_key(
                group[0].provider_display_name, fallback=group[0].provider_id
            ),
        )
        for model in sorted(
            provider_models,
            key=lambda item: (
                model_name_sort_key(item.display_name, model_id=item.model_id),
                item.key.casefold(),
            ),
            reverse=True,
        )
    )


RUNTIME_MODEL = "__ouro_runtime_model__"


@dataclass(eq=False, repr=False)
class ModelControls:
    nav: WorkflowContext
    session: SessionState
    active_run: Callable[[], bool]
    remember_configuration: Callable[[], None]

    async def select_model(self, selector: str) -> None:
        applies_to_next_request = self.active_run()
        try:
            model = await self.nav.client.select_model(selector)
        except Exception as exc:  # noqa: BLE001
            self.nav.notify_error(exc, title="Could not select the model")
            return
        self.remember_configuration()
        if applies_to_next_request:
            self.nav.notify(
                f"The next model request will use {status_model_label(model)}.", markup=False
            )

    async def action_cycle_approval(self) -> None:
        if not self.session.allows("configure"):
            return
        revision = self.session.revision
        try:
            current = await self.nav.client.session_approval_mode()
        except Exception as exc:  # noqa: BLE001 - application errors are user-visible.
            self.nav.notify_error(exc, title="Could not load approval settings")
            return
        if revision == self.session.revision:
            await self.set_approval_mode(_next_cycle_value(TUI_SAFE_APPROVAL_CYCLE, current))

    async def apply_approval_command(self, argument: str) -> bool:
        parts = argument.strip().casefold().split()
        if not parts:
            return False
        head, rest = parts[0], parts[1:]
        if head == "revoke":
            if not rest or not self.session.session_id:
                self.nav.notify_error(
                    "Use /approval revoke <identity> in an open session.", severity="warning"
                )
                return False
            identity = argument.strip().split(maxsplit=1)[1]
            try:
                revoked = await self.nav.client.sessions.revoke_tool_grant(identity)
            except Exception as exc:
                self.nav.notify_error(exc, title="Could not revoke tool approval")
                return False
            if not revoked:
                self.nav.notify_error(f"No session approval for {identity}.", severity="warning")
                return False
            self.nav.notify(f"Revoked session approval for {identity}", markup=False)
            return True
        if not rest and "/" in head:
            mode_part, suffix = head.split("/", 1)
            mode_value = "full_auto" if mode_part == "auto" else mode_part
            if mode_value in SESSION_APPROVAL_MODES and suffix == "away":
                return await self.set_approval_mode(mode_value, unattended=True)
        mode_value = "full_auto" if head == "auto" else head
        if mode_value in SESSION_APPROVAL_MODES and not rest:
            return await self.set_approval_mode(mode_value)
        if head in {"away", "unattended"}:
            if not rest:
                return await self.set_unattended("")
            if len(rest) == 1 and rest[0] in {"on", "off"}:
                return await self.set_unattended(rest[0])
            self.nav.notify_error(
                "Use /approval away, /approval away on, or /approval away off.",
                severity="warning",
            )
            return False
        self.nav.notify_error(
            "Use /approval ask, review, auto, or away [on|off].",
            severity="warning",
        )
        return False

    async def set_approval_mode(
        self,
        value: str,
        *,
        unattended: bool | None = None,
        notify: bool = True,
    ) -> bool:
        if value not in SESSION_APPROVAL_MODES:
            self.nav.notify_error(
                "Use /approval ask, review, auto, or away [on|off].",
                severity="warning",
            )
            return False
        try:
            mode = await self.nav.client.set_session_approval_mode(
                cast(SessionApprovalMode, value), unattended=unattended
            )
        except Exception as exc:  # noqa: BLE001 - application validation is user-visible.
            self.nav.notify_error(exc, title="Could not change approval settings")
            return False
        self.session.approval_mode = mode
        if unattended is not None:
            self.session.unattended = unattended
        self.remember_configuration()
        if notify:
            summary = approval_effect_summary(mode, unattended=self.session.unattended)
            if self.active_run() or unattended is not None:
                summary = f"{summary} Existing requests stay pending."
            self.nav.notify(summary, markup=False)
        return True

    async def set_unattended(self, value: str = "", *, notify: bool = True) -> bool:
        normalized = value.strip().casefold()
        if normalized not in {"", "on", "off"}:
            self.nav.notify_error(
                "Use /approval away, /approval away on, or /approval away off.",
                severity="warning",
            )
            return False
        revision = self.session.revision
        try:
            enabled = (
                not await self.nav.client.session_unattended()
                if normalized == ""
                else normalized == "on"
            )
            if revision != self.session.revision:
                return False
            await self.nav.client.set_session_unattended(enabled)
        except Exception as exc:  # noqa: BLE001
            self.nav.notify_error(exc, title="Could not change unattended settings")
            return False
        self.session.unattended = enabled
        self.remember_configuration()
        if notify:
            summary = approval_effect_summary(self.session.approval_mode, unattended=enabled)
            if self.active_run():
                summary = f"{summary} Existing requests stay pending."
            self.nav.notify(summary, markup=False)
        return True

    def action_thinking_settings(self) -> None:
        if not self.session.allows("configure"):
            return
        self.nav.start(self.edit_reasoning, exclusive=True, group="navigation")

    async def action_cycle_thinking(self) -> None:
        if not self.session.allows("configure"):
            return
        try:
            state = await self.nav.client.session_reasoning()
        except Exception as exc:  # noqa: BLE001 - application errors are user-visible.
            self.nav.notify_error(exc, title="Could not load thinking settings")
            return
        values = _available_reasoning_values(state)
        if len(values) < 2:
            return
        await self.set_reasoning(_next_cycle_value(values, reasoning_value(state.effective)))

    async def edit_reasoning(self) -> None:
        try:
            with self.nav.loading(None):
                state = await self.nav.client.session_reasoning()
        except Exception as exc:  # noqa: BLE001 - application errors are user-visible.
            self.nav.notify_error(exc, title="Could not load thinking settings")
            return
        choices = reasoning_choices(
            state.capability,
            selected=reasoning_value(state.effective),
            requested=state.requested,
            theme=self.nav.theme(),
        )
        if not choices:
            self.nav.notify(
                "Thinking settings cannot be changed for the selected model.",
                markup=False,
            )
            return
        selected = await self.nav.choose(
            ChoiceScreen(
                title=MODEL_THINKING_LABEL.upper(),
                placeholder=None,
                choices=choices,
                initial_value=reasoning_value(state.effective),
            )
        )
        if selected is not None:
            with self.nav.loading(None):
                await self.set_reasoning(selected)

    async def set_reasoning(self, value: str) -> None:
        try:
            current = await self.nav.client.session_reasoning()
            request = reasoning_request(value, current.requested)
            await self.nav.client.set_session_reasoning(request)
        except Exception as exc:  # noqa: BLE001 - Runtime owns capability validation.
            self.nav.notify_error(exc, title="Could not change thinking settings")
            return
        self.remember_configuration()


def _next_cycle_value(values: Sequence[str], current: str) -> str:
    """Return the next canonical option, wrapping back to the first."""

    return values[(values.index(current) + 1) % len(values)] if current in values else values[0]


def reasoning_value(request: ReasoningRequest | None) -> str:
    if request is None:
        return "default"
    return request.effort or request.mode


def _available_reasoning_values(state: ModelReasoningState) -> tuple[str, ...]:
    return reasoning_values(state.capability)


def status_model_label(model: AvailableModel) -> str:
    return "" if model.is_offline else model_display_label(model)

from collections.abc import Awaitable, Callable, Iterable

from ouro.config.models import AvailableModel
from ouro.config.views import CompactionConfigView, ToolExecutionConfigView
from ouro.kernel.permissions import PermissionMode
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.session import DEFAULT_MODEL
from ouro.tui.runtime.models import (
    TuiCompactionConfiguration,
    TuiToolConfiguration,
    TuiToolExecutionConfiguration,
)
from ouro.tui.terminal.presentation import PERMISSION_LABELS, THINKING_LABELS
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction, positive_float, positive_int
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.model_choices import (
    _RUNTIME_MODEL,
    REASONING_REQUESTS,
    ModelSourceMenu,
    reasoning_value,
)


class CompactionConfigurationScreen(FormScreen[TuiCompactionConfiguration]):
    """Edit compaction policy through the shared grouped inline menu."""

    def __init__(
        self,
        config: CompactionConfigView,
        *,
        models: tuple[AvailableModel, ...],
        on_auto: Callable[[bool], Awaitable[None]],
        theme: TuiTheme = DEFAULT_TUI_THEME,
        system_default_model: AvailableModel | None = None,
    ) -> None:
        self._initial_tui_theme = theme
        self._on_auto = on_auto
        self._system_default_model = system_default_model
        policy = config.policy
        configured_model = (
            DEFAULT_MODEL
            if config.model.use_default_model
            else f"{config.model.provider_id}/{config.model.endpoint_id}"
            if config.model.has_dedicated_endpoint
            else _RUNTIME_MODEL
        )
        self._model_menu = ModelSourceMenu(
            models,
            conversation=Choice(_RUNTIME_MODEL, "Conversation model", group="MODEL SOURCE"),
            theme=theme,
        )
        reasoning = reasoning_value(config.model.reasoning)
        configured_capability = self._model(configured_model)
        reasoning_options = _compaction_reasoning_options(configured_capability)
        if reasoning not in reasoning_options:
            reasoning = "default"
        values = {
            "compaction-strategy": config.strategy_id,
            "compaction-fallback": config.fallback_strategy_id or _NO_FALLBACK,
            "compaction-trigger": str(policy["trigger_ratio"]),
            "compaction-target": str(policy["target_ratio"]),
            "compaction-model": configured_model,
            "compaction-temperature": _optional_text(config.model.temperature),
            "compaction-max-output": _optional_text(config.model.max_output_tokens),
            "compaction-reasoning": reasoning,
        }

        super().__init__(
            title="CONTEXT COMPACTION",
            values=values,
            toggles={"compaction-auto": bool(policy["auto_enabled"])},
            save=SaveAction("compaction-save"),
        )

    async def activate(self, key: str) -> None:
        if key == "compaction-model":
            selected = await self.pick(
                "COMPACTION MODEL",
                self._model_choices(),
                placeholder="Filter models…",
                initial_value=self.values[key],
            )
            if selected is not None:
                self.values[key] = selected
                options = _compaction_reasoning_options(self._model(selected))
                if self.values["compaction-reasoning"] not in options:
                    self.values["compaction-reasoning"] = "default"

    async def _save_field(self, field_id: str, value: str) -> tuple[Choice, ...] | None:
        if field_id == "compaction-max-output" and value.strip().casefold() == "auto":
            value = ""
        return await super()._save_field(field_id, value)

    def _model_choices(self) -> tuple[Choice, ...]:
        return self._model_menu.choices(
            self.values["compaction-model"],
            has_default=self._system_default_model is not None,
            theme=theme_for(self),
        )

    def draft(self) -> TuiCompactionConfiguration:
        strategy = self.values["compaction-strategy"]
        fallback = self.values["compaction-fallback"]
        model = self.values["compaction-model"]
        if model == DEFAULT_MODEL and self._system_default_model is None:
            raise ValueError("Choose an available model or set a default model first.")
        trigger = _ratio(self.values["compaction-trigger"], "Start at usage (0–1)")
        target = _ratio(self.values["compaction-target"], "Reduce to usage (0–1)")
        if target >= trigger:
            raise ValueError("Set 'Reduce to usage' lower than 'Start at usage'.")
        if fallback == strategy:
            raise ValueError("Choose a different fallback strategy or turn the fallback off.")
        max_output_tokens = _optional_positive_int(
            self.values["compaction-max-output"], "Max output tokens"
        )
        return TuiCompactionConfiguration(
            strategy_id=strategy,
            fallback_strategy_id=None if fallback == _NO_FALLBACK else fallback,
            trigger_ratio=trigger,
            target_ratio=target,
            model_key=None if model == _RUNTIME_MODEL else model,
            temperature=(
                _optional_bounded_float(
                    self.values["compaction-temperature"], "Temperature", minimum=0.0, maximum=2.0
                )
            ),
            max_output_tokens=max_output_tokens,
            reasoning=_reasoning_request(self.values["compaction-reasoning"]),
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        v = self.values
        for key, label in (
            ("compaction-strategy", "Compaction method"),
            ("compaction-fallback", "Backup method"),
        ):
            method = {_NO_FALLBACK: "None", "builtin.llm_summary": "Summarize older messages"}.get(
                v[key], v[key]
            )
            yield Choice(key, label, group="STRATEGY", trailing=method, disabled=True)
        yield FieldSpec(
            "compaction-auto",
            "Automatic compaction",
            "STRATEGY",
            "toggle",
            on_toggle=self._on_auto,
        )
        yield FieldSpec(
            "compaction-trigger",
            "Start at usage (0–1)",
            "THRESHOLDS",
            empty="Required",
            placeholder="Enter a ratio from 0 to 1",
        )
        yield FieldSpec(
            "compaction-target",
            "Reduce to usage (0–1)",
            "THRESHOLDS",
            empty="Required",
            placeholder="Enter a ratio below the trigger",
        )
        key = v["compaction-model"]
        yield Choice(
            "compaction-model",
            "Compaction model",
            group="MODEL",
            trailing=self._model_menu.label(key),
        )
        yield FieldSpec(
            "compaction-temperature",
            "Temperature",
            "MODEL",
            empty="Endpoint default",
            placeholder="Leave blank to use the endpoint default",
        )
        yield FieldSpec(
            "compaction-max-output",
            "Max output tokens",
            "MODEL",
            empty="Auto",
            placeholder="Leave blank for automatic sizing",
        )
        model = self._model(key)
        disabled = model is not None and model.reasoning.activation == "unsupported"
        value = v["compaction-reasoning"]
        yield FieldSpec(
            "compaction-reasoning",
            "Thinking",
            "MODEL",
            "select",
            options=_compaction_reasoning_options(model),
            trailing="Unsupported"
            if disabled
            else ""
            if value in {"enabled", "disabled"}
            else THINKING_LABELS[value],
            enabled=False if value == "disabled" else None,
            disabled=disabled,
        )

    def _model(self, key: str) -> AvailableModel | None:
        if key == DEFAULT_MODEL:
            return self._system_default_model
        return self._model_menu.model(key)


def _reasoning_request(value: str) -> ReasoningRequest | None:
    if value == "default":
        return None
    try:
        return REASONING_REQUESTS[value]
    except KeyError as exc:
        raise ValueError(f"Unsupported thinking option: {value}") from exc


def _compaction_reasoning_options(model: AvailableModel | None) -> tuple[str, ...]:
    if model is None:
        return tuple(THINKING_LABELS)
    if model.reasoning.activation == "unsupported":
        return ("default",)
    values = ["default", "enabled"]
    if model.reasoning.activation == "toggle":
        values.append("disabled")
    values.extend(model.reasoning.supported_efforts)
    return tuple(values)


class ToolConfigurationScreen(FormScreen[TuiToolExecutionConfiguration]):
    """Edit shared limits and open the execution and approval menus."""

    def __init__(
        self,
        config: ToolExecutionConfigView,
        *,
        on_update: Callable[[TuiToolExecutionConfiguration], Awaitable[ToolExecutionConfigView]],
        on_open: Callable[[str], Awaitable[None]],
    ) -> None:
        self._save_settings = on_update
        self._on_open = on_open
        super().__init__(
            title="TOOL",
            toggles={"tool-execution-mode": config.mode == "parallel"},
            values={
                "tool-max-concurrency": str(config.max_concurrency),
                "tool-max-output": str(config.max_output_chars),
            },
            save=SaveAction("tool-config-save", hint="Limits"),
        )

    async def activate(self, key: str) -> None:
        await self._on_open(key)

    def draft(self) -> TuiToolExecutionConfiguration:
        return TuiToolExecutionConfiguration(
            max_concurrency=positive_int(self.values["tool-max-concurrency"], "Max at once"),
            max_output_chars=positive_int(self.values["tool-max-output"], "Output limit"),
        )

    def fields(self) -> Iterable[FieldSpec | Choice]:
        yield FieldSpec(
            "tool-execution-mode",
            "Run together",
            "GENERAL",
            "toggle",
            badges=("Off", "On"),
            on_toggle=lambda parallel: self._save_settings(
                TuiToolExecutionConfiguration(mode="parallel" if parallel else "sequential")
            ),
        )
        for key, label, unit in (
            ("tool-max-concurrency", "Max at once", "tool"),
            ("tool-max-output", "Output limit", "character"),
        ):
            value = self.values[key]
            try:
                count = int(value)
                trailing = f"{count:,} {unit}{'' if count == 1 else 's'}"
            except ValueError:
                trailing = value or "Required"
            yield FieldSpec(
                key, label, "GENERAL", trailing=trailing, placeholder="Enter a positive integer"
            )
        yield Choice("execution", "Execution", group="MODES")
        yield Choice("approval", "Approval", group="MODES")


_PTC_MODES: dict[str, bool | None] = {"default": None, "ptc": True, "native": False}


def _route_label(ptc: bool | None) -> str:
    if ptc is None:
        return "default"
    return "ptc" if ptc else "native"


class ToolExecutionScreen(ChoiceScreen):
    """Switch tool calling modes and configure per-tool PTC routes."""

    def __init__(
        self,
        config: ToolExecutionConfigView,
        *,
        tools: tuple[TuiToolConfiguration, ...],
        on_update: Callable[[TuiToolExecutionConfiguration], Awaitable[ToolExecutionConfigView]],
    ) -> None:
        self._save_settings = on_update
        self._tools = {t.identity or t.name: t for t in tools if t.available}
        self._ptc = config.ptc
        super().__init__(
            title="EXECUTION",
            description=(
                "In native mode, the agent calls tools directly. "
                "In ptc mode, it can run code to call selected tools."
            ),
            placeholder="Filter tools…",
            interaction_hint=self.BACK_HINT,
            choices=self._routes(),
            on_select=self._select_mode,
        )

    def _routes(self) -> tuple[Choice, ...]:
        choices = [
            Choice("ptc-enabled", "Execution mode", trailing_badge=_route_label(self._ptc.enabled))
        ]
        if self._ptc.enabled:
            overrides = self._ptc.tools
            for key in sorted(self._tools.keys() | overrides.keys()):
                tool = self._tools.get(key)
                ptc = overrides.get(key, tool.ptc_by_default) if tool else overrides[key]
                choices.append(
                    Choice(
                        f"ptc:{key}",
                        tool.display_name if tool else key,
                        group="PTC ROUTING",
                        description=key,
                        trailing=_route_label(ptc),
                    )
                )
        return tuple(choices)

    async def _save_mode(self, update: TuiToolExecutionConfiguration) -> tuple[Choice, ...] | None:
        try:
            self._ptc = (await self._save_settings(update)).ptc
        except Exception as exc:
            self.notify(str(exc), title="Could not save tool mode", severity="error", markup=False)
            return None
        return self._routes()

    async def _select_mode(self, key: str) -> tuple[Choice, ...] | None:
        if key == "ptc-enabled":
            return await self._save_mode(
                TuiToolExecutionConfiguration(ptc_enabled=not self._ptc.enabled)
            )

        identity = key.removeprefix("ptc:")
        tool = self._tools.get(identity)
        name = tool.display_name if tool else identity
        theme = theme_for(self)
        current = _route_label(self._ptc.tools.get(identity))

        async def save_route(value: str) -> None:
            revision = self.page_revision
            choices = await self._save_mode(
                TuiToolExecutionConfiguration(ptc_tools={identity: _PTC_MODES[value]})
            )
            if choices is not None and self.page_revision == revision:
                self.pop_page(choices=choices)

        self.push_page(
            title=f"EXECUTION{theme.inline_separator}{name}",
            placeholder=None,
            choices=tool_mode_choices(
                _PTC_MODES,
                current=current,
                default=_route_label(tool.ptc_by_default) if tool else "",
                theme=theme,
            ),
            initial_value=current,
            on_select=save_route,
        )
        return None


TOOL_PERMISSION_CHOICES: dict[str, PermissionMode | None] = {
    "default": None,
    "auto": "auto",
    "approval": "approval",
    "deny": "deny",
}


_TOOL_SOURCE_LABELS = {
    "builtin": "Built-in",
    "mcp": "MCP",
    "builtin_plugin": "Plugin",
    "user_plugin": "Plugin",
    "unavailable": "Unavailable",
}


_TOOL_SOURCE_ORDER = {"Unavailable": 0, "Built-in": 1, "MCP": 2, "Plugin": 3}


def tool_approval_choices(tools: tuple[TuiToolConfiguration, ...]) -> tuple[Choice, ...]:
    ordered = sorted(
        tools,
        key=lambda tool: (
            _TOOL_SOURCE_ORDER[_TOOL_SOURCE_LABELS[tool.source]],
            (tool.plugin_name or tool.plugin_id or "").casefold(),
            (tool.plugin_id or "").casefold(),
            tool.display_name.casefold(),
            tool.name.casefold(),
        ),
    )
    choices: list[Choice] = []
    for tool in ordered:
        source = _TOOL_SOURCE_LABELS[tool.source]
        plugin_name = tool.plugin_name or tool.plugin_id
        label = tool.display_name
        if source == "Plugin" and plugin_name:
            label = f"{plugin_name}: {label}"
        choices.append(
            Choice(
                tool.name,
                label,
                group=source,
                trailing=PERMISSION_LABELS[
                    (tool.effective_permission if tool.available else None) or "unavailable"
                ],
                disabled=tool.permission_control == "tool",
            )
        )
    return tuple(choices)


def tool_mode_choices(
    modes: Iterable[str], *, current: str, default: str, theme: TuiTheme
) -> tuple[Choice, ...]:
    return tuple(
        Choice(
            value,
            value,
            trailing=default if value == "default" else "",
            marker=theme.selected_choice_marker if value == current else "",
        )
        for value in modes
    )


_NO_FALLBACK = "__ouro_no_fallback__"


def _optional_positive_int(raw: str, label: str) -> int | None:
    return positive_int(raw, label) if raw.strip() else None


def _ratio(raw: str, label: str) -> float:
    value = positive_float(raw, label)
    if value > 1:
        raise ValueError(f"{label} must not exceed 1")
    return value


def _optional_bounded_float(
    raw: str, label: str, *, minimum: float, maximum: float
) -> float | None:
    if not raw.strip():
        return None
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{label} must be a number") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}")
    return value


def _optional_text(value: object | None) -> str:
    return "" if value is None else str(value)
